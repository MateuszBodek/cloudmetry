import unittest

from streamlit.testing.v1 import AppTest


class FuelTabTests(unittest.TestCase):
    def test_consumed_fuel_is_displayed_to_two_decimal_places(self) -> None:
        app = AppTest.from_string(
            """
import pandas as pd
from dashboard.historical.tabs.fuel import render_fuel_tab

render_fuel_tab(pd.Series({"total_fuel_consumed_l": 12.3456}), pd.DataFrame())
"""
        ).run(timeout=20)

        self.assertFalse(app.exception)
        table = app.dataframe[0].value.set_index("Metryka")
        self.assertEqual(table.loc["Zużyte paliwo (L)", "Wartość"], "12.35")

    def test_afr_health_uses_severity_color_above_the_table(self) -> None:
        for status, severity in (
            ("Well Tuned (<3% trim)", "success"),
            ("Moderate Correction (3-8% trim)", "warning"),
            ("Needs Retune (>8% trim)", "error"),
        ):
            with self.subTest(status=status):
                app = AppTest.from_string(
                    f"""
import pandas as pd
from dashboard.historical.tabs.fuel import render_fuel_tab

render_fuel_tab(
    pd.Series({{"afr_tuning_health_band": {status!r}}}),
    pd.DataFrame(),
)
"""
                ).run(timeout=20)

                self.assertFalse(app.exception)
                self.assertEqual(getattr(app, severity)[0].value, status)
                self.assertEqual(len(app.dataframe), 0)

    def test_missing_afr_health_is_reported_as_unknown(self) -> None:
        app = AppTest.from_string(
            """
import pandas as pd
from dashboard.historical.tabs.fuel import render_fuel_tab

render_fuel_tab(pd.Series(dtype=object), pd.DataFrame())
"""
        ).run(timeout=20)

        self.assertFalse(app.exception)
        self.assertTrue(
            any(
                "Brak danych o kondycji strojenia AFR." in element.value
                for element in app.info
            )
        )


if __name__ == "__main__":
    unittest.main()
