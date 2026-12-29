from datetime import datetime, timezone
from utilities.temperature import grab_forecast
from utilities.timesync import is_time_synchronized
from utilities import connectivity
from utilities.animator import Animator
from setup import colours, fonts, frames
from rgbmatrix import graphics
import logging
from config import CLOCK_FORMAT

# Setup
CLOCK_FONT = fonts.large_bold
CLOCK_POSITION = (0, 11)
DAY_COLOUR = colours.LIGHT_ORANGE
NIGHT_COLOUR = colours.LIGHT_BLUE
# Gentle offline reminder: a 2x2 orange dot in the top-left corner once the
# internet has been down this long (short blips stay invisible).
OFFLINE_GRACE_SECS = 300
OFFLINE_DOT_COLOUR = colours.ORANGE

class ClockScene(object):
    def __init__(self):
        super().__init__()
        self._last_time = None
        self.today_sunrise = None
        self.today_sunset = None
        self.last_fetch_date = None  # Store the date of the last forecast fetch
        self._forecast_retry_after = 0

    def calculate_sunrise_sunset(self):
        now = datetime.now()

        try:
            # Only fetch forecast if it's a new day or if no cached data
            if self.last_fetch_date != now.date() and now.timestamp() > self._forecast_retry_after:
                forecast = grab_forecast(tag="ClockScene")
                if not forecast:  # None or empty list
                    logging.error("Forecast data missing or API error.")
                    self._forecast_retry_after = now.timestamp() + 300  # 5 min cooldown
                    return None, None

                for day in forecast:
                    forecast_date = day['startTime'][:10]
                    if forecast_date == now.strftime('%Y-%m-%d'):
                        # Parse UTC sunrise and sunset times
                        utc_sunrise = datetime.strptime(day['values']['sunriseTime'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
                        utc_sunset = datetime.strptime(day['values']['sunsetTime'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)

                        # Cache values
                        self.today_sunrise = utc_sunrise
                        self.today_sunset = utc_sunset
                        self.last_fetch_date = now.date()

        except Exception as e:
            logging.error(f"Error fetching forecast: {e}")
            self._forecast_retry_after = now.timestamp() + 300  # 5 min cooldown
            return None, None

        return self.today_sunrise, self.today_sunset

    @Animator.KeyFrame.add(frames.PER_SECOND * 1)
    def clock(self, count):
        if len(self._data) or getattr(self, "_iss_active", False):
            self._redraw_time = True
            return

        now = datetime.now()
        clock_format = "%l:%M" if CLOCK_FORMAT == "12hr" else "%H:%M"
        current_time = now.strftime(clock_format)

        utc_sunrise, utc_sunset = self.calculate_sunrise_sunset()
        now_utc = datetime.now(timezone.utc)

        # A Pi has no hardware clock: if NTP sync is explicitly lost (no
        # network), the displayed time is untrustworthy — show it in red so
        # a wrong clock is a visible fault, not a silent lie. (Red also still
        # means "sunrise/sunset unknown", i.e. the weather API unreachable —
        # both red states share the same root cause: no connectivity.)
        if is_time_synchronized() is False:
            clock_color = colours.RED
        elif utc_sunrise is None or utc_sunset is None:
            clock_color = colours.RED
        elif utc_sunrise <= now_utc < utc_sunset:
            clock_color = DAY_COLOUR
        else:
            clock_color = NIGHT_COLOUR

        if self._last_time and (self._last_time != current_time or getattr(self, "_redraw_time", False)):
            graphics.DrawText(
                self.canvas,
                CLOCK_FONT,
                CLOCK_POSITION[0],
                CLOCK_POSITION[1],
                colours.BLACK,
                self._last_time,
            )

        self._last_time = current_time

        graphics.DrawText(
            self.canvas,
            CLOCK_FONT,
            CLOCK_POSITION[0],
            CLOCK_POSITION[1],
            clock_color,
            current_time,
        )

        self._redraw_time = False

        # Offline reminder dot — drawn every tick (4 pixels, cheap) so it
        # appears within a minute of the probe noticing and clears itself
        # when connectivity returns. The glyphs start at y=2, so the top
        # two rows are ours to use.
        dot = (
            OFFLINE_DOT_COLOUR
            if connectivity.offline_seconds() > OFFLINE_GRACE_SECS
            else colours.BLACK
        )
        for px in (0, 1):
            for py in (0, 1):
                self.canvas.SetPixel(px, py, dot.red, dot.green, dot.blue)