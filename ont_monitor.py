"""
Huawei ONT Optical Signal Monitor
===================================
Logs into your Huawei fiber ONT's web admin page and reads the optical
Rx power (signal strength) periodically. A weakening Rx power over
days/weeks is often an early warning of a fiber problem (dirty
connector, bent cable, ISP-side issue) *before* it shows up as packet
loss or an outage.

SETUP REQUIRED (firmware-specific — see notes below):
    1. pip install selenium
    2. Download the matching "WebDriver" for your browser
       (e.g. chromedriver for Chrome: https://chromedriver.chromium.org/)
       and make sure it's on your PATH.
    3. Put your router login in ont_credentials.txt (created on first run) -- NOT in this file.
    4. You MUST find the correct CSS selectors for your specific
       firmware — see "HOW TO FIND YOUR SELECTORS" below. Every
       Huawei ONT web UI version labels/places things slightly
       differently, so the selectors here are placeholders.

Usage:
    python ont_monitor.py            # logs one reading and exits
    python ont_monitor.py --loop 300 # logs every 300 seconds, forever
"""

import argparse
import csv
import os
import re
import sys
import time
import traceback
from datetime import datetime

ROUTER_URL = "http://192.168.100.1"

# The router login is kept in a SEPARATE file (ont_credentials.txt, next to this
# script) so that replacing/updating this script never overwrites your login.
CREDENTIALS_FILE = "ont_credentials.txt"


class FatalMonitorError(Exception):
    """A problem that retrying can't fix (missing login details, rejected login)."""


def load_credentials():
    """Read the router login from ont_credentials.txt. Creates a template if missing."""
    if not os.path.exists(CREDENTIALS_FILE):
        with open(CREDENTIALS_FILE, "w", encoding="utf-8") as f:
            f.write("username=PUT_YOUR_ROUTER_USERNAME_HERE\n"
                    "password=PUT_YOUR_ROUTER_PASSWORD_HERE\n")
        raise FatalMonitorError(
            f"Created {os.path.abspath(CREDENTIALS_FILE)} -- open it, replace the two "
            f"PUT_YOUR_... values with your router login, save, then start again.")

    values = {}
    with open(CREDENTIALS_FILE, encoding="utf-8-sig") as f:   # -sig tolerates Notepad's BOM
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip().lower()] = value.strip()

    username = values.get("username", "")
    password = values.get("password", "")
    if (not username or not password
            or "PUT_YOUR" in username or "PUT_YOUR" in password):
        raise FatalMonitorError(
            f"{os.path.abspath(CREDENTIALS_FILE)} still has empty or placeholder values. "
            f"It needs two lines:  username=...  and  password=...")
    return username, password


LOG_FILE = "ont_optical_log.csv"

# --- Trend-based degradation alert ---
# Compares each new reading against the average of recent past readings.
# If it's worse by more than DEGRADATION_THRESHOLD_DB, that's an early
# warning sign the fiber line is degrading, before it becomes an outage.
BASELINE_WINDOW = 20          # how many recent readings to average
DEGRADATION_THRESHOLD_DB = 3  # dB worse than baseline to trigger an alert
MIN_READINGS_BEFORE_ALERTING = 5  # need some history first

# --- HOW TO FIND YOUR SELECTORS -------------------------------------------
# 1. Log into the router normally in Chrome/Edge.
# 2. Navigate to the page that shows optical power — commonly under a
#    menu called "System Info", "Status", "WAN", "Network Info", or
#    "Device Info" — look for a field like "Rx Power(dBm)" or
#    "RXPower" or "Optical Receive Power".
# 3. Right-click that value -> Inspect. In DevTools, right-click the
#    highlighted HTML element -> Copy -> Copy selector.
# 4. Paste that into RX_POWER_SELECTOR below. Do the same for the
#    username/password input fields and the login button if the
#    defaults below don't match your login page.
# ----------------------------------------------------------------------

USERNAME_FIELD_SELECTOR = "#txt_Username"
PASSWORD_FIELD_SELECTOR = "#txt_Password"     # confirm this matches your login page
LOGIN_BUTTON_SELECTOR = "#loginbutton"
# THE KEY FACT: the optical table is NOT in the main page. The router loads it
# inside <iframe id="menuIframe">, and Selenium can only see inside a frame after
# explicitly switching into it. (Screenshots show the frame's content, which is why
# the page always LOOKED loaded while every lookup timed out.)
CONTENT_FRAME_ID = "menuIframe"

# NOTE: "#ref_rx" is the *Reference Value* column ("-27 to -3 dBm"), NOT the live
# reading, so it must not be used. Instead find the row labelled "RX Optical Power"
# and take the cell right next to it (the "Current Value"). Tried in this order:
RX_VALUE_XPATHS = (
    # 1) the row's label cell carries a fixed internal key, independent of language
    "//td[@bindtext='amp_optic_rxpower']/following-sibling::td[1]",
    # 2) match on the visible label text instead
    "//table[@id='optic_status_table']//tr[contains(translate(normalize-space(td[1]), "
    "'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'rx optical power')]/td[2]",
)
# Used only if the label lookup finds nothing (position-based, so more fragile):
RX_POWER_SELECTOR = "#optic_status_table > tbody > tr:nth-child(4) > td:nth-child(2)"

# A real reading is ONE number, e.g. "-20.71 dBm". This rejects the reference
# range ("-27 to -3 dBm"), blanks, and unrelated rows such as TX power ("2.1 dBm"
# passes the pattern but is positive, so it is rejected by the range check below).
RX_READING_PATTERN = re.compile(r"^-?\d+(\.\d+)?\s*dBm$", re.IGNORECASE)
WAN_STATUS_SELECTOR = None                     # optional, same idea

# The Optical Information page loads via sidebar link clicks rather than a
# URL change (the address bar stays on index.asp). On this firmware,
# "Optical Information" is nested inside "System Info" and only appears
# in the sidebar after clicking that parent menu first. Both confirmed
# via Inspect -> Copy selector.
SYSTEM_INFO_SELECTOR = "#name_Systeminfo"
OPTICAL_MENU_SELECTOR = "#name_opticinfo"


def read_ont_status(show_browser: bool = False):
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC

    username, password = load_credentials()
    rx_seen = set()   # candidate texts seen while hunting for the Rx reading

    options = webdriver.ChromeOptions()
    if not show_browser:
        options.add_argument("--headless=new")
    # Headless Chrome defaults to a small window, which can make a
    # responsive sidebar menu render/behave differently than in a normal
    # window. Force a large, consistent size either way.
    options.add_argument("--window-size=1600,1000")
    options.add_argument("--ignore-certificate-errors")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    # Prevent Chrome's built-in password-breach warning popup from
    # intercepting clicks during automated login.
    options.add_argument("--disable-features=PasswordLeakDetection,PasswordManagerOnboarding")
    options.add_experimental_option("prefs", {
        "credentials_enable_service": False,
        "profile.password_manager_leak_detection": False,
    })
    driver = webdriver.Chrome(options=options)

    try:
        print("  -> opening router page...")
        driver.get(ROUTER_URL)
        wait = WebDriverWait(driver, 30)

        print("  -> waiting for login form...")
        # Login
        user_field = wait.until(EC.presence_of_element_located(
            (By.CSS_SELECTOR, USERNAME_FIELD_SELECTOR)))
        pass_field = driver.find_element(By.CSS_SELECTOR, PASSWORD_FIELD_SELECTOR)
        user_field.send_keys(username)
        pass_field.send_keys(password)
        print("  -> logging in...")
        driver.find_element(By.CSS_SELECTOR, LOGIN_BUTTON_SELECTOR).click()

        def login_rejected(d):
            # The router shows this notice after a failed login attempt.
            try:
                return d.find_element(By.ID, "DivErrPage").is_displayed()
            except Exception:
                return False

        # After clicking Log In the page reloads. Wait for EITHER the logged-in
        # menu OR the router's "Incorrect User Name/Password" notice.
        wait.until(lambda d: d.find_elements(By.CSS_SELECTOR, SYSTEM_INFO_SELECTOR)
                   or login_rejected(d))
        if login_rejected(driver):
            raise FatalMonitorError(
                "The router REJECTED the login (incorrect user name/password). Check "
                f"{CREDENTIALS_FILE}. Stopping so we don't keep retrying -- this router "
                "locks logins after 3 failed attempts.")

        def click_selector(css_selector):
            elem = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, css_selector)))
            elem.click()

        # "System Info" must be clicked first to reveal the "Optical
        # Information" submenu item underneath it.
        print("  -> logged in, clicking System Info...")
        click_selector(SYSTEM_INFO_SELECTOR)
        time.sleep(1)  # brief settle for the submenu to expand

        print("  -> clicking Optical Information...")
        click_selector(OPTICAL_MENU_SELECTOR)

        print("  -> waiting for Rx power value to appear...")
        # The router's own web server can be slow under repeated automated
        # polling, so give this step real headroom rather than a fixed
        # sleep — WebDriverWait polls repeatedly rather than blocking idle.
        long_wait = WebDriverWait(driver, 60)

        def find_rx_reading(d):
            """Return the live Rx reading text once it's present, else False."""
            # Re-enter the frame on EVERY poll: while the router is still loading
            # the optical page the frame's document gets replaced, which would
            # leave a one-time switch pointing at a dead page.
            try:
                d.switch_to.default_content()
                d.switch_to.frame(CONTENT_FRAME_ID)
            except Exception:
                return False                     # frame not there yet -- keep polling

            candidates = [(By.XPATH, x) for x in RX_VALUE_XPATHS]
            candidates.append((By.CSS_SELECTOR, RX_POWER_SELECTOR))
            for by, selector in candidates:
                for el in d.find_elements(by, selector):
                    try:
                        text = el.text.strip()
                    except Exception:            # element went stale mid-refresh
                        continue
                    if text:
                        rx_seen.add(text)
                    if RX_READING_PATTERN.match(text):
                        value = float(text.lower().replace("dbm", "").strip())
                        # Rx power on a working GPON link is negative; a positive
                        # number is some other row (e.g. TX power), not Rx.
                        if value < 0:
                            return text
            return False

        rx_power = long_wait.until(find_rx_reading)
        driver.switch_to.default_content()

        print(f"  -> got Rx power: {rx_power}")

        wan_status = None
        if WAN_STATUS_SELECTOR:
            wan_status = driver.find_element(By.CSS_SELECTOR, WAN_STATUS_SELECTOR).text.strip()

        return rx_power, wan_status
    except Exception as exc:
        # Capture what the (possibly headless) browser was actually
        # looking at when it failed, so we can diagnose without needing
        # --show-browser.
        try:
            driver.save_screenshot("ont_monitor_last_failure.png")
            with open("ont_monitor_last_failure.html", "w", encoding="utf-8") as f:
                f.write(driver.page_source)
            print("  -> saved failure screenshot and page source")
            if not isinstance(exc, FatalMonitorError):
                # The optical table lives inside a frame, so the top-level source
                # above never contains it -- save the frame's own source too.
                try:
                    driver.switch_to.default_content()
                    driver.switch_to.frame(CONTENT_FRAME_ID)
                    with open("ont_monitor_last_failure_frame.html", "w", encoding="utf-8") as f:
                        f.write(driver.page_source)
                    print("  -> also saved the content frame's source (ont_monitor_last_failure_frame.html)")
                except Exception as frame_error:
                    print(f"  -> could not read the content frame: {type(frame_error).__name__}")
                if rx_seen:
                    print(f"  -> cell text it did find (none was a single dBm reading): {sorted(rx_seen)}")
                else:
                    print("  -> found no Rx cell at all (neither the label lookup nor the fallback matched anything)")
        except Exception as screenshot_error:
            print(f"  -> could ALSO not save failure screenshot: {screenshot_error}")
        raise
    finally:
        if show_browser:
            print("  (leaving browser open for 10s so you can see its state)")
            time.sleep(10)
        driver.quit()


def parse_dbm(value):
    """Extract the numeric dBm value from a string like '-19.43 dBm'."""
    if not value:
        return None
    try:
        return float(value.replace("dBm", "").strip())
    except ValueError:
        return None


def check_for_degradation(new_rx_dbm):
    """
    Compares new_rx_dbm against the average of recent past readings.
    Returns (is_degraded, baseline_avg) -- baseline_avg is None if there
    isn't enough history yet.
    """
    if new_rx_dbm is None or not os.path.exists(LOG_FILE):
        return False, None

    past_values = []
    with open(LOG_FILE, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            v = parse_dbm(row.get("rx_power_dbm"))
            if v is not None:
                past_values.append(v)

    recent = past_values[-BASELINE_WINDOW:]
    if len(recent) < MIN_READINGS_BEFORE_ALERTING:
        return False, None

    baseline_avg = sum(recent) / len(recent)
    # Rx power is negative; "worse" means a lower (more negative) number.
    is_degraded = (baseline_avg - new_rx_dbm) >= DEGRADATION_THRESHOLD_DB
    return is_degraded, baseline_avg


def log_reading(show_browser: bool = False):
    new_file = not os.path.exists(LOG_FILE)
    ts = datetime.now().isoformat(timespec="seconds")
    try:
        rx_power, wan_status = read_ont_status(show_browser=show_browser)
        print(f"{ts}  Rx power: {rx_power}  WAN: {wan_status}")
    except FatalMonitorError:
        raise
    except Exception:
        rx_power, wan_status = None, None
        print(f"{ts}  FAILED to read ONT status:")
        traceback.print_exc()

    # Check against history BEFORE appending this reading, so the
    # baseline reflects prior readings only, not including this one.
    new_rx_dbm = parse_dbm(rx_power)
    is_degraded, baseline_avg = check_for_degradation(new_rx_dbm)

    with open(LOG_FILE, "a", newline="") as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(["timestamp", "rx_power_dbm", "wan_status"])
        writer.writerow([ts, rx_power, wan_status])

    if is_degraded:
        msg = (f"Rx power is {new_rx_dbm:.2f} dBm, "
               f"{baseline_avg - new_rx_dbm:.1f} dB worse than your "
               f"recent average of {baseline_avg:.2f} dBm")
        print(f"  [DEGRADATION ALERT] {msg}")
        notify("Fiber signal degrading", msg)


LOCK_FILE = "ont_monitor.lock"
CONSOLE_LOG_FILE = "ont_monitor.log"
MAX_CONSOLE_LOG_BYTES = 5 * 1024 * 1024  # roll the log over at ~5 MB

_lock_handle = None  # kept open for the life of the process


def redirect_output_to_file(path):
    """
    Send everything that would be printed (including tracebacks) to a log
    file. Needed when running detached with pythonw.exe, which has no
    console at all. Rolls the old log aside if it has grown large.
    """
    try:
        if os.path.exists(path) and os.path.getsize(path) > MAX_CONSOLE_LOG_BYTES:
            old = path + ".old"
            if os.path.exists(old):
                os.remove(old)
            os.rename(path, old)
    except OSError:
        pass
    log = open(path, "a", buffering=1, encoding="utf-8")  # line-buffered
    sys.stdout = log
    sys.stderr = log


def acquire_single_instance_lock():
    """
    Returns True if this is the only running copy, False if another copy
    already holds the lock. The OS drops the lock automatically if the
    process exits or crashes, so there's no stale-lock cleanup to do.
    Prevents accidentally stacking several monitors (and several Chromes).
    """
    global _lock_handle
    _lock_handle = open(LOCK_FILE, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            _lock_handle.seek(0)
            msvcrt.locking(_lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(_lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def main():
    # Always work relative to this script's own folder, so the log/CSV
    # files land in the same place no matter how or where it's launched
    # (double-click, Task Scheduler, a different terminal folder, etc).
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    parser = argparse.ArgumentParser()
    parser.add_argument("--loop", type=int, default=0,
                         help="Seconds between readings; 0 = run once")
    parser.add_argument("--show-browser", action="store_true",
                         help="Show the Chrome window instead of running headless (for debugging)")
    parser.add_argument("--background", action="store_true",
                         help="Write all output to ont_monitor.log instead of the console. "
                              "Used by start_ont_monitor.bat so it can run with no window.")
    args = parser.parse_args()

    if args.background or sys.stdout is None:
        redirect_output_to_file(CONSOLE_LOG_FILE)

    if args.loop > 0 and not acquire_single_instance_lock():
        print("Another ont_monitor is already running -- exiting this copy.")
        return

    try:
        if args.loop <= 0:
            log_reading(show_browser=args.show_browser)
        else:
            print(f"Logging every {args.loop}s to {LOG_FILE}. Ctrl+C to stop.")
            try:
                while True:
                    log_reading(show_browser=args.show_browser)
                    time.sleep(args.loop)
            except KeyboardInterrupt:
                print("\nStopped.")
    except FatalMonitorError as e:
        print(f"\nSTOPPED: {e}")


if __name__ == "__main__":
    main()
