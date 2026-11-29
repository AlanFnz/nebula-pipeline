"""Finder-style audio drops on the actual clip and waveform widgets."""
import copy
import shutil
from pathlib import Path

from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent
from PySide6.QtWidgets import QApplication

from nebula.audio.synth_visual_sound import audio_output, default_sound
from nebula.sources.synth_video import video_composition
from nebula.ui.studio_task import Task
from test_synth_montage import footage, montage, project
from test_synth_montage_selection import window as montage_window
from test_synth_soundtrack_integration import soundtrack, studio


def drop_files(widget, urls):
    mime = QMimeData()
    mime.setUrls(urls)
    # Near the end of the lane, far from the project origin.
    point = QPoint(widget.width() * 3 // 4, widget.height() // 2)
    actions = Qt.DropAction.CopyAction | Qt.DropAction.MoveAction
    for kind in (QDragEnterEvent, QDragMoveEvent, QDropEvent):
        position = QPointF(point) if kind is QDropEvent else point
        event = kind(position, actions, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(widget, event)
        if not event.isAccepted():
            return False
        assert event.dropAction() == Qt.DropAction.CopyAction
    return True


def finish_import(pool):
    assert pool.waitForDone(8000)
    QApplication.processEvents()


def test_drop_on_video_adds_at_zero_without_changing_playhead_or_clips(studio, footage, soundtrack):
    studio.set_composition(video_composition(footage))
    studio.show()
    QApplication.processEvents()
    studio.timeline.setValue(20)
    before = copy.deepcopy(studio.composition)
    assert drop_files(studio.section_timeline, [QUrl.fromLocalFile(soundtrack['path'])])
    finish_import(studio.jobs)
    track = studio.composition['soundtrack']
    assert track['path'] == soundtrack['path'] and track['in'] == track['offset'] == 0
    assert audio_output(studio.sequence) == 'soundtrack'
    assert studio.timeline.value() == 20 and studio.composition['sections'] == before['sections']
    assert studio.soundtrack_lane.isVisible() and studio.soundtrack_dialog is None
    studio.undo_composition()
    assert studio.composition == before


def test_drop_on_wave_replaces_trim_and_output_and_undo_restores_both(studio, soundtrack, tmp_path):
    original = dict(soundtrack, offset=-2., export_audio='silent', **{'in': 1., 'out': 4.})
    studio.apply_soundtrack(original)
    sound = dict(default_sound(), output='silent')
    studio.composer.commit(dict(studio.composition, generated_sound=sound), 'sound')
    before = copy.deepcopy(studio.composition)
    studio.show()
    QApplication.processEvents()
    path = tmp_path / 'New track.WAV'
    shutil.copyfile(soundtrack['path'], path)
    assert drop_files(studio.soundtrack_lane, [QUrl.fromLocalFile(str(path))])
    finish_import(studio.jobs)
    track = studio.composition['soundtrack']
    assert track['id'] == original['id'] and track['path'] == str(path)
    assert track['in'] == track['offset'] == 0 and track['out'] == original['duration']
    assert audio_output(studio.sequence) == 'soundtrack'
    studio.undo_composition()
    assert studio.composition == before
    assert audio_output(studio.sequence) == 'silent'
    studio.redo_composition()
    assert studio.soundtrack_lane.track == track


def test_invalid_or_ambiguous_drops_preserve_the_applied_soundtrack(studio, soundtrack, tmp_path):
    studio.apply_soundtrack(soundtrack)
    before = copy.deepcopy(studio.composition)
    history = len(studio.undo_compositions)
    studio.show()
    QApplication.processEvents()
    audio = QUrl.fromLocalFile(soundtrack['path'])
    image = tmp_path / 'image.png'
    image.touch()
    for urls in ([audio, audio], [QUrl.fromLocalFile(str(image))], [QUrl('https://example.org/a.wav')]):
        assert not drop_files(studio.section_timeline, urls)
    broken = tmp_path / 'corrupt.wav'
    broken.write_bytes(b'no audio')
    assert drop_files(studio.section_timeline, [QUrl.fromLocalFile(str(broken))])
    finish_import(studio.jobs)
    assert studio.composition == before and len(studio.undo_compositions) == history
    assert 'Soundtrack import' in studio.status.text()


def test_montage_clip_accepts_an_audio_file_as_project_soundtrack(montage_window, soundtrack):
    window = montage_window
    before = copy.deepcopy(window.document)
    window.seek(12)
    assert drop_files(window.timeline, [QUrl.fromLocalFile(soundtrack['path'])])
    finish_import(window.pool)
    track = window.document['soundtrack']
    assert Path(track['path']).is_file() and track['offset'] == 0
    assert window.frame == 12 and window.document['clips'] == before['clips']
    assert window.wave.isVisible()
    window.undo()
    assert window.document == before


def test_montage_only_applies_the_last_audio_drop(montage_window, soundtrack, monkeypatch):
    window = montage_window
    completions = []

    def capture(function, done, failed):
        completions.append((done, failed))
        return Task(function)

    monkeypatch.setattr(window, 'task', capture)
    monkeypatch.setattr(window, 'refresh_waveform', lambda: None)
    urls = [QUrl.fromLocalFile(soundtrack['path'])]
    assert drop_files(window.timeline, urls)
    first = window.soundtrack_import_task
    assert drop_files(window.timeline, urls)
    assert first.cancel.event.is_set()
    completions[0][0](dict(soundtrack, name='Superseded'))
    assert 'soundtrack' not in window.document
    completions[1][0](soundtrack)
    completions[0][1]('Superseded failure')
    assert window.document['soundtrack'] == soundtrack
    assert 'Superseded' not in window.status.text() and len(window.undo_stack) == 1
