from django.test import TestCase

from leads.verifier import clean_email


class DomainTypoCorrectionTest(TestCase):
    def test_common_gmail_typos_auto_corrected(self):
        typos = [
            'manishnaiduwui@hmail.com',
            'user@gnail.com',
            'user@gmail.con',
            'user@gmail.co',
            'user@gmail.cm',
            'user@gmaul.com',
        ]
        for raw in typos:
            cleaned, corrected = clean_email(raw)
            self.assertTrue(corrected, f'Expected correction for {raw}')
            self.assertTrue(cleaned.endswith('@gmail.com'), f'Got {cleaned} for {raw}')

    def test_valid_gmail_unchanged(self):
        cleaned, corrected = clean_email('user@gmail.com')
        self.assertFalse(corrected)
        self.assertEqual(cleaned, 'user@gmail.com')

