"""Soundtrack authoring and lifecycle integration for the Studio window."""
from __future__ import annotations

import copy
import math
import time
from collections import OrderedDict
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Signal
from PySide6.QtWidgets import QFileDialog, QPushButton

from nebula.core.media import Cancellation
from nebula.audio.synth_soundtrack import normalize_soundtrack, probe_soundtrack, waveform_peaks
from nebula.audio.synth_soundtrack_preview import SoundtrackPreview
from nebula.ui.synth_soundtrack_ui import AUDIO_FILE_FILTER, SoundtrackDialog, SoundtrackLane


class SoundtrackSignals(QObject):
    done = Signal(object)
    failed = Signal(str)


class SoundtrackJob(QRunnable):
    def __init__(self, *, path=None, track=None, from_drop=False):
        super().__init__()
        self.path, self.track = path, copy.deepcopy(track)
        self.from_drop = from_drop
        self.cancel = Cancellation()
        self.signals = SoundtrackSignals()

    def run(self):
        try:
            result = probe_soundtrack(self.path, self.cancel) if self.path else waveform_peaks(self.track, self.cancel)
            self.cancel.check()
            self.signals.done.emit(result)
        except Exception as error:
            self.signals.failed.emit(str(error) or 'Soundtrack preparation cancelled')


class SoundtrackStudio:
    def init_soundtrack(self):
        self.soundtrack_dialog = None
        self.soundtrack_import_job = None
        self.soundtrack_wave_job = None
        self.soundtrack_wave_key = None
        self.soundtrack_wave_cache = OrderedDict()
        self.soundtrack_monitor_volume = 1.
        self.soundtrack_monitor_muted = False
        self.soundtrack_playback = SoundtrackPreview(self)
        self.soundtrack_playback.statusChanged.connect(self.soundtrack_status_changed)

    def build_soundtrack_lane(self, layout):
        self.soundtrack_lane = SoundtrackLane()
        self.soundtrack_lane.hide()
        self.soundtrack_lane.seekRequested.connect(self.seek_soundtrack)
        self.soundtrack_lane.editRequested.connect(self.open_soundtrack)
        self.soundtrack_lane.offsetRequested.connect(self.move_soundtrack)
        layout.addWidget(self.soundtrack_lane)

    def build_soundtrack_action(self, layout):
        self.soundtrack_button = QPushButton('Soundtrack')
        self.soundtrack_button.setProperty('compact', True)
        self.soundtrack_button.setProperty('secondaryAction', True)
        self.soundtrack_button.setToolTip('Import, trim and position project audio. You can also drop an audio file on the timeline to start it at 0:00.')
        self.soundtrack_button.clicked.connect(self.open_soundtrack)
        layout.addWidget(self.soundtrack_button)

    def authored_soundtrack(self):
        return (self.composition or self.sequence or {}).get('soundtrack')

    def soundtrack_status_changed(self, status):
        if hasattr(self, 'soundtrack_lane'):
            self.soundtrack_lane.set_status(status)
        if self.soundtrack_dialog:
            self.soundtrack_dialog.set_status(status)

    def open_soundtrack(self, checked=False):
        if not self.composition:
            self.status.setText('Use this sequence in the composer to edit its soundtrack.')
            return
        if self.audition_pending():
            self.status.setText('Keep or discard the temporary variation before editing the soundtrack.')
            return
        if self.soundtrack_dialog is None:
            dialog = SoundtrackDialog(self)
            self.soundtrack_dialog = dialog
            dialog.trackEdited.connect(self.apply_soundtrack)
            dialog.importRequested.connect(self.import_soundtrack_dialog)
            dialog.relinkRequested.connect(lambda: self.import_soundtrack_dialog(relink=True))
            dialog.removeRequested.connect(lambda: self.apply_soundtrack(None))
            dialog.monitorVolumeChanged.connect(self.set_soundtrack_monitor_volume)
            dialog.monitorMutedChanged.connect(self.set_soundtrack_monitor_muted)
            dialog.reactivityRequested.connect(self.open_audio_reactivity)
            dialog.finished.connect(lambda _result: self.cancel_soundtrack_import())
        self.soundtrack_dialog.set_track(self.authored_soundtrack(), self.sequence['duration'])
        self.soundtrack_dialog.set_monitor(self.soundtrack_monitor_volume, self.soundtrack_monitor_muted)
        self.soundtrack_dialog.set_busy(self.soundtrack_import_job is not None)
        self.soundtrack_dialog.set_status(self.soundtrack_playback.status)
        self.soundtrack_dialog.show()
        self.soundtrack_dialog.raise_()
        self.soundtrack_dialog.activateWindow()

    def set_soundtrack_monitor_volume(self, volume):
        self.soundtrack_monitor_volume = max(0., min(1., float(volume)))
        self.soundtrack_playback.set_monitor_volume(self.soundtrack_monitor_volume)

    def set_soundtrack_monitor_muted(self, muted):
        self.soundtrack_monitor_muted = bool(muted)
        config = (self.preview_sequence() or {}).get('generated_sound')
        self.soundtrack_playback.set_monitor_muted(self.soundtrack_monitor_muted or bool(config and config['output'] != 'existing'))

    def import_soundtrack_dialog(self, checked=False, *, relink=False):
        track = self.authored_soundtrack()
        path, _ = QFileDialog.getOpenFileName(self.soundtrack_dialog or self,
            'Relink soundtrack' if relink else 'Import soundtrack',
            str(Path(track['path']).parent) if track else '',
            AUDIO_FILE_FILTER)
        if path: self.start_soundtrack_import(path, relink=relink)

    def can_drop_soundtrack(self):
        dialog = self.soundtrack_dialog
        return (self.composition is not None and not self.closing and not self.still_poster
                and not self.comparison and not self.audition_pending() and self.discovery_session is None
                and not (dialog and dialog.isVisible() and dialog.has_pending_changes()))

    def start_soundtrack_import(self, path, *, relink=False, from_drop=False):
        if not self.composition or self.audition_pending(): return
        self.cancel_soundtrack_import()
        job = SoundtrackJob(path=str(path), from_drop=from_drop)
        job.document_identity = self.document_identity
        job.previous_track = copy.deepcopy(self.authored_soundtrack())
        job.relink = relink
        self.soundtrack_import_job = job
        self.pending_jobs.append(job)
        if self.soundtrack_dialog:
            self.soundtrack_dialog.set_busy(True)
            self.soundtrack_dialog.set_status('Reading audio… Close this window to cancel.')
        self.status.setText('Reading soundtrack…')
        job.signals.done.connect(lambda track, j=job: self.soundtrack_imported(j, track))
        job.signals.failed.connect(lambda error, j=job: self.soundtrack_import_failed(j, error))
        self.jobs.start(job)

    def cancel_soundtrack_import(self):
        job, self.soundtrack_import_job = self.soundtrack_import_job, None
        if job: job.cancel.cancel()
        if self.soundtrack_dialog: self.soundtrack_dialog.set_busy(False)

    def _release_soundtrack_job(self, job):
        if job in self.pending_jobs: self.pending_jobs.remove(job)

    def soundtrack_imported(self, job, track):
        self._release_soundtrack_job(job)
        if self.closing or self.soundtrack_import_job is not job: return
        self.soundtrack_import_job = None
        if self.soundtrack_dialog: self.soundtrack_dialog.set_busy(False)
        if job.document_identity is not self.document_identity or job.previous_track != self.authored_soundtrack(): return
        previous = job.previous_track
        if previous:
            track.update(id=previous['id'], gain=previous['gain'], end_mode=previous['end_mode'])
            if not job.from_drop:
                track.update(offset=previous['offset'], export_audio=previous['export_audio'])
            if job.relink:
                if track['duration'] + 1e-9 < previous['out']:
                    self.soundtrack_status_changed('Replacement audio is shorter than Out. Choose a longer file, or use Replace to reset the trim.')
                    return
                for key in ('in', 'out', 'name'): track[key] = previous[key]
        if not self.apply_soundtrack(track, select_output=job.from_drop):
            return False
        if job.relink:
            # Retry playback only after the replacement passes validation.
            # Rejected media must not disconnect the original track.
            self.soundtrack_playback.set_track(None)
        self.refresh_soundtrack()
        self.status.setText('Soundtrack starts at 0:00. Drag the waveform to move it.' if job.from_drop else
                            'Soundtrack ready. Clip durations are unchanged.')
        return True

    def soundtrack_import_failed(self, job, error):
        self._release_soundtrack_job(job)
        if self.closing or self.soundtrack_import_job is not job: return
        self.soundtrack_import_job = None
        if self.soundtrack_dialog: self.soundtrack_dialog.set_busy(False)
        self.soundtrack_status_changed(error)
        self.status.setText(f'Soundtrack import: {error}')

    def apply_soundtrack(self, track, *, select_output=False):
        if not self.composition or not self.composer or self.audition_pending(): return False
        try:
            track = normalize_soundtrack(track) if track is not None else None
            sound = self.composition.get('generated_sound')
            switch_output = select_output and sound and sound['output'] != 'existing'
            if track == self.authored_soundtrack() and not switch_output: return True
            project = copy.deepcopy(self.composition)
            if track is None:
                project.pop('soundtrack', None)
                project.get('source', {}).pop('soundtrack', None)
                project.pop('audio_reactivity', None)
                project.get('source', {}).pop('audio_reactivity', None)
            else:
                project['soundtrack'] = track
            if switch_output:
                project['generated_sound']['output'] = 'existing'
            # Composer reports validation failures through a signal rather than
            # raising. Validate here so import completion can report success.
            from nebula.documents.synth_composition import normalize_composition
            project = normalize_composition(project)
            self.composer.commit(project, 'soundtrack')
            return True
        except (ValueError, TypeError, KeyError) as error:
            message = str(error)
            if 'Audio mapping' in message and 'Hz' in message:
                message = ('Replacement audio cannot cover an existing response frequency band. '
                           'Adjust the response frequency range first, then replace or relink the soundtrack.')
            self.soundtrack_status_changed(message)
            self.status.setText(message)
            return False

    def move_soundtrack(self, offset):
        if (not self.composition or not self.composer or self.audition_pending() or
                self.comparison or self.soundtrack_import_job):
            return
        if (self.soundtrack_dialog and self.soundtrack_dialog.isVisible() and
                self.soundtrack_dialog.has_pending_changes()):
            self.status.setText('Apply or close the pending Soundtrack edits before moving the track.')
            return
        track = self.authored_soundtrack()
        if track:
            self.apply_soundtrack(dict(track, offset=offset))

    def refresh_soundtrack(self):
        if not hasattr(self, 'soundtrack_lane'): return
        track = (self.preview_sequence() or {}).get('soundtrack')
        duration = (self.sequence or {}).get('duration', self.preset['loop_seconds'])
        self.soundtrack_lane.set_track(track, duration, (self.sequence or {}).get('fps', 30))
        self.soundtrack_lane.set_editable(bool(self.composition and self.composer and
            not self.audition_pending() and not self.comparison and not self.soundtrack_import_job))
        self.soundtrack_lane.setVisible(track is not None)
        self.soundtrack_button.setText('Soundtrack' if track else '+ Soundtrack')
        self.soundtrack_button.setEnabled(self.composition is not None)
        if hasattr(self, 'soundtrack_action'):
            self.soundtrack_action.setEnabled(self.composition is not None)
        self.soundtrack_playback.set_track(track)
        if self.soundtrack_dialog:
            self.soundtrack_dialog.set_track(self.authored_soundtrack(), duration)
            self.soundtrack_dialog.set_busy(self.soundtrack_import_job is not None)
            self.soundtrack_dialog.set_status(self.soundtrack_playback.status)
        key = None
        if track:
            identity = track.get('identity', {})
            key = (track['path'], identity.get('size'), identity.get('mtime_ns'), track['duration'])
        if key != self.soundtrack_wave_key:
            if self.soundtrack_wave_job: self.soundtrack_wave_job.cancel.cancel()
            self.soundtrack_wave_job = None
            self.soundtrack_wave_key = key
            self.soundtrack_lane.set_peaks([])
            if key in self.soundtrack_wave_cache:
                self.soundtrack_lane.set_peaks(self.soundtrack_wave_cache[key])
                self.soundtrack_wave_cache.move_to_end(key)
            elif track:
                self.soundtrack_lane.set_status(self.soundtrack_playback.status or 'Preparing waveform…')
                job = SoundtrackJob(track=track)
                job.wave_key = key
                self.soundtrack_wave_job = job
                self.pending_jobs.append(job)
                job.signals.done.connect(lambda peaks, j=job: self.soundtrack_wave_ready(j, peaks))
                job.signals.failed.connect(lambda error, j=job: self.soundtrack_wave_failed(j, error))
                self.jobs.start(job, -1)
        self.sync_soundtrack(force=True)
        self.refresh_audio_reactivity()
        self.refresh_visual_sound()

    def soundtrack_wave_ready(self, job, peaks):
        self._release_soundtrack_job(job)
        if self.closing or self.soundtrack_wave_job is not job: return
        self.soundtrack_wave_job = None
        self.soundtrack_wave_cache[job.wave_key] = peaks
        while len(self.soundtrack_wave_cache) > 4: self.soundtrack_wave_cache.popitem(last=False)
        self.soundtrack_lane.set_peaks(peaks)
        self.soundtrack_lane.set_status(self.soundtrack_playback.status)

    def soundtrack_wave_failed(self, job, error):
        self._release_soundtrack_job(job)
        if self.closing or self.soundtrack_wave_job is not job: return
        self.soundtrack_wave_job = None
        self.soundtrack_lane.set_status(error)

    def seek_soundtrack(self, seconds):
        value = max(0, min(self.timeline.maximum(), round(seconds * self.preview_fps())))
        if value == self.timeline.value(): self.scrub(value)
        else: self.timeline.setValue(value)

    def sync_soundtrack(self, *, force=False, seconds=None):
        if not hasattr(self, 'timeline') or self.closing: return
        if seconds is None:
            seconds = self.timeline.value() / self.preview_fps()
            if self.play.isChecked() and self.active_preview_scope().count:
                elapsed = self.play_origin + (time.monotonic() - self.play_started) * self.preview_fps()
                whole = math.floor(elapsed)
                scope = self.active_preview_scope()
                seconds = (scope.frame_at(whole % max(1, scope.count)) + elapsed - whole) / self.preview_fps()
        self.soundtrack_lane.set_time(seconds)
        # Sampled effect auditions are separate from the project transport.
        playing = self.play.isChecked() and not self.discovery_session and bool(self.active_preview_scope().count)
        self.soundtrack_playback.sync(seconds, playing, force=force)
        self.sync_audio_reactivity(seconds)
        self.sync_visual_sound(seconds, playing, force)

    def reset_soundtrack_work(self):
        self.reset_visual_sound()
        self.reset_audio_reactivity_work()
        self.cancel_soundtrack_import()
        if self.soundtrack_wave_job: self.soundtrack_wave_job.cancel.cancel()
        self.soundtrack_wave_job = None
        self.soundtrack_wave_key = None
        self.soundtrack_playback.set_track(None)
        if self.soundtrack_dialog: self.soundtrack_dialog.hide()

    def close_soundtrack(self):
        self.reset_soundtrack_work()
        self.soundtrack_playback.close()
        self.close_visual_sound()
