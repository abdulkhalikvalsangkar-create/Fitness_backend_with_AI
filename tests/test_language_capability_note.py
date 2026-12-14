"""The language DETECTOR only decides which language to reply in; nothing
told the model what it may truthfully claim when asked about its own
language support, so it answered "what languages can you answer in" from
general training knowledge and listed languages (Urdu, Arabic, ...) this
app does not actually support — seen live in a deployed log. Every system
prompt the chat can be answered from must state the real, current list.
"""

import unittest

from packages.chains import personal
from packages.chains.language import SUPPORTED_LANGUAGES


class LanguageCapabilityNoteTests(unittest.TestCase):
    def test_personal_agent_system_names_every_supported_language(self) -> None:
        for name in SUPPORTED_LANGUAGES:
            self.assertIn(name, personal.SYSTEM)

    def test_document_system_names_every_supported_language(self) -> None:
        for name in SUPPORTED_LANGUAGES:
            self.assertIn(name, personal.DOCUMENT_SYSTEM)

    def test_casual_system_names_every_supported_language(self) -> None:
        for name in SUPPORTED_LANGUAGES:
            self.assertIn(name, personal.CASUAL_SYSTEM)

    def test_note_stays_in_sync_with_supported_languages(self) -> None:
        # The note is built FROM SUPPORTED_LANGUAGES, not hand-copied, so a
        # 7th language added there can never silently drift out of sync here.
        self.assertIn(", ".join(SUPPORTED_LANGUAGES), personal._LANGUAGE_CAPABILITY_NOTE)


if __name__ == "__main__":
    unittest.main()
