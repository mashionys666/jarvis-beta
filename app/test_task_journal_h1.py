import tempfile
import unittest
from pathlib import Path

from core.file_store import write_json
from core.task_journal import (clear_channel_checkpoints, clear_task_checkpoint,
                               list_task_checkpoints, load_task_checkpoint,
                               save_task_checkpoint)


class TaskJournalH1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def save(self, name, **kwargs):
        save_task_checkpoint(name, data_dir=self.base, **kwargs)

    def load(self, **kwargs):
        return load_task_checkpoint(data_dir=self.base, **kwargs)

    def test_legacy_and_multiple_tasks(self):
        legacy = self.base / 'task_journal' / 'latest.json'
        write_json(legacy, {'prompt': 'legacy', 'saved_at': 1})
        self.save('A', task_id='a')
        a = self.load(task_id='a')
        self.save('B', task_id='b')
        b = self.load(task_id='b')
        self.assertEqual(self.load()['prompt'], 'B')
        clear_task_checkpoint(b, data_dir=self.base)
        self.assertEqual(self.load(), a)
        clear_task_checkpoint(a, data_dir=self.base)
        self.assertEqual(self.load()['prompt'], 'legacy')
        clear_task_checkpoint(self.load(), data_dir=self.base)
        self.assertIsNone(self.load())

    def test_revision_guards_and_no_resurrection(self):
        self.save('A', task_id='a')
        old = self.load(task_id='a')
        with self.assertRaises(ValueError):
            self.save('unversioned replacement', task_id='a')
        self.save('updated', task_id='a', expected_revision=old['revision'])
        new = self.load(task_id='a')
        clear_task_checkpoint(old, task_id='a', data_dir=self.base)
        self.assertEqual(self.load(task_id='a'), new)
        with self.assertRaises(ValueError):
            self.save('stale', task_id='a', expected_revision=old['revision'])
        clear_task_checkpoint(new, task_id='a', data_dir=self.base)
        with self.assertRaises(ValueError):
            self.save('stale', task_id='a', expected_revision=new['revision'])
        self.assertIsNone(self.load(task_id='a'))

    def test_channels_and_clear(self):
        self.save('desktop', task_id='same')
        self.save('mobile', task_id='same', channel='mobile')
        self.assertEqual(self.load(task_id='same', channel='mobile')['channel'], 'mobile')
        self.assertEqual(len(list_task_checkpoints(data_dir=self.base)), 1)
        clear_channel_checkpoints(channel='desktop', data_dir=self.base)
        self.assertIsNone(self.load())
        self.assertEqual(self.load(channel='mobile')['prompt'], 'mobile')

    def test_old_save_preserves_older_task_and_id_validation(self):
        self.save('first')
        self.save('second')
        self.assertEqual(len(list_task_checkpoints(data_dir=self.base)), 2)
        with self.assertRaises(ValueError):
            self.save('bad', task_id='../bad')
        with self.assertRaises(ValueError):
            self.load(channel='other')


if __name__ == '__main__':
    unittest.main()
