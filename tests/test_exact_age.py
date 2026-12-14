"""The assistant was reporting a coarse age_band ("25-34") instead of the
user's actual age when asked "what is my age" — even though date_of_birth
is already stored. Computing an exact age is simple, deterministic date
arithmetic (today's date minus a stored one); it does not need a tool call,
and the model should never be asked to do this arithmetic itself from a raw
date, which it does unreliably.

Privacy note this preserves rather than breaks: Profile.date_of_birth is
explicitly kept out of prompts (see its own docstring in
packages/domain/models.py) — only a derived whole-years integer is ever
exposed, never the date itself. An age in years is not the re-identifying
part; the exact calendar date is.
"""

import unittest
from datetime import date, timedelta
from unittest import mock

from packages.chains.personal import _exact_age, render_context_summary
from packages.domain.models import Profile, UserContext


class ExactAgeTests(unittest.TestCase):
    def test_none_when_no_date_of_birth(self) -> None:
        self.assertIsNone(_exact_age(None))

    def test_computes_whole_years_elapsed(self) -> None:
        with mock.patch("packages.chains.personal.date") as fake_date:
            fake_date.today.return_value = date(2026, 12, 14)
            fake_date.side_effect = lambda *a, **kw: date(*a, **kw)
            self.assertEqual(_exact_age(date(1994, 1, 1)), 32)

    def test_birthday_not_yet_reached_this_year_rounds_down(self) -> None:
        with mock.patch("packages.chains.personal.date") as fake_date:
            fake_date.today.return_value = date(2026, 1, 1)
            fake_date.side_effect = lambda *a, **kw: date(*a, **kw)
            # Born 1994-12-31: as of 2026-01-01, the Dec 2026 birthday has
            # not happened yet, so they are still 31, not 32.
            self.assertEqual(_exact_age(date(1994, 12, 31)), 31)

    def test_birthday_exactly_today_counts_as_had(self) -> None:
        with mock.patch("packages.chains.personal.date") as fake_date:
            fake_date.today.return_value = date(2026, 6, 15)
            fake_date.side_effect = lambda *a, **kw: date(*a, **kw)
            self.assertEqual(_exact_age(date(2000, 6, 15)), 26)


class RenderContextSummaryAgeTests(unittest.TestCase):
    def _context_with(self, **profile_kwargs) -> UserContext:
        context = UserContext(user_id="u1")
        context.profile = Profile(**profile_kwargs)
        return context

    def test_exact_age_is_used_when_date_of_birth_is_known(self) -> None:
        context = self._context_with(date_of_birth=date(1994, 1, 1), age_band="25-34")
        with mock.patch("packages.chains.personal.date") as fake_date:
            fake_date.today.return_value = date(2026, 12, 14)
            fake_date.side_effect = lambda *a, **kw: date(*a, **kw)
            summary = render_context_summary(context)
        self.assertIn("age 32", summary)
        self.assertNotIn("25-34", summary)

    def test_raw_date_of_birth_never_appears_in_the_summary(self) -> None:
        context = self._context_with(date_of_birth=date(1994, 1, 1))
        summary = render_context_summary(context)
        self.assertNotIn("1994", summary)

    def test_the_summary_says_the_age_is_already_computed_from_a_dob_on_file(self) -> None:
        # Real bug: with just a bare "age 22" in the summary, the model had
        # no way to tell this apart from a self-reported figure, and
        # invented a caveat ("I don't have a date of birth stored... let me
        # know if that's out of date") that was flatly wrong -- the date of
        # birth is exactly where the number came from. The summary line
        # must say so explicitly, in words the model can't reasonably
        # contradict.
        context = self._context_with(date_of_birth=date(1994, 1, 1))
        summary = render_context_summary(context)
        self.assertIn("date of birth on file", summary)
        self.assertIn("do not say you lack a", summary)

    def test_falls_back_to_age_band_when_no_date_of_birth(self) -> None:
        context = self._context_with(date_of_birth=None, age_band="25-34")
        summary = render_context_summary(context)
        self.assertIn("25-34", summary)

    def test_no_age_mentioned_when_neither_is_on_file(self) -> None:
        context = self._context_with(date_of_birth=None, age_band=None, display_name="Abdul")
        summary = render_context_summary(context)
        self.assertNotIn("age", summary.lower())


if __name__ == "__main__":
    unittest.main()
