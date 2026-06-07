import json
import logging
import os.path
import queue
import re
import threading
from time import sleep

import AppKit
import CoreLocation
import CoreWLAN
import Foundation
import webview

# NOTE: https://github.com/r0x0r/pywebview/issues/496
from objc import nil, registerMetaDataForSelector  # pylint: disable=unused-import # noqa F401

from tiny_wifi_analyzer.series import (
    CHANNEL_BAND_5,
    CHANNEL_BAND_6,
    CHANNEL_BAND_24,
)
from tiny_wifi_analyzer.series import (
    to_series as series_from_networks,
)

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

update_queue = queue.Queue()
is_closing = False
scanner_thread = None
scanner_pause_event = threading.Event()
debug_scan_count = 0

webview.settings["ALLOW_DOWNLOADS"] = True


class PyChannel:
    def __init__(self, channel):
        self.channel_band = channel.channelBand()
        self.channel_number = channel.channelNumber()
        self.channel_width = self._convert_width_enum_to_mhz(channel.channelWidth())
        self.span_direction = self._parse_span_direction_from_description(
            channel.description()
        )

    def _convert_width_enum_to_mhz(self, width_enum):
        """Convert CoreWLAN channel width enum to MHz."""
        width_map = {
            CoreWLAN.kCWChannelWidth20MHz: 20,
            CoreWLAN.kCWChannelWidth40MHz: 40,
            CoreWLAN.kCWChannelWidth80MHz: 80,
            CoreWLAN.kCWChannelWidth160MHz: 160,
        }
        return width_map.get(width_enum, 20)  # default to 20 MHz

    def _parse_span_direction_from_description(self, description):
        """Parse the span direction (e.g., HT40+, HT40-) from the channel description string."""
        match = re.search(r".*channelWidth=\{\d+MHz(?:\(([+-])1\))?\}", description)
        if match:
            direction = match.group(1)
            if direction == "+":
                return "upper"
            elif direction == "-":
                return "lower"
        return None

    def __repr__(self):
        return "<CWChannel> [channel_band={}, channel_number={}, channel_width={}, span_direction={}]".format(
            self.channel_band,
            self.channel_number,
            self.channel_width,
            self.span_direction,
        )


class PyNetwork:
    def __init__(self, network):
        self.ssid = network.ssid()
        self.bssid = network.bssid()
        # self.security = network.security()
        self.rssi = network.rssiValue()
        self.channel = PyChannel(network.wlanChannel())
        self.ibss = network.ibss()

    def __repr__(self):
        return "<CWNetwork> [ssid={}, bssid={}, rssi={}, channel={}, ibss={}]".format(
            self.ssid, self.bssid, self.rssi, self.channel, self.ibss
        )


def scan():
    client = CoreWLAN.CWWiFiClient.alloc().init()
    iface_default = client.interface()
    name = iface_default.interfaceName()

    nws, err = iface_default.scanForNetworksWithName_error_(None, None)
    nws = [PyNetwork(nw) for nw in nws]

    return name, nws


def get_supported_bands():
    client = CoreWLAN.CWWiFiClient.alloc().init()
    iface_default = client.interface()
    channels = iface_default.supportedWLANChannels()

    supported_bands = {"24": False, "5": False, "6": False}

    for channel in channels:
        band = channel.channelBand()
        if band == CHANNEL_BAND_24:
            supported_bands["24"] = True
        elif band == CHANNEL_BAND_5:
            supported_bands["5"] = True
        elif band == CHANNEL_BAND_6:
            supported_bands["6"] = True

    return supported_bands


def start_scanner(interval_ms: int) -> threading.Thread:
    def loop():
        while not is_closing:
            if scanner_pause_event.is_set():
                sleep(0.1)
                continue
            try:
                name, nws = scan()
                update_queue.put((name, nws))
                # # track and optionally log scan count
                # global debug_scan_count
                # debug_scan_count += 1
                # logger.debug(
                #     "debug_scan_count=%d networks=%d", debug_scan_count, len(nws)
                # )
            except Exception as e:  # pragma: no cover - platform specific
                logger.warning("scan failed: %s", e)
            # sleep for interval
            sleep(max(0.05, interval_ms / 1000.0))

    t = threading.Thread(target=loop, name="scanner", daemon=True)
    t.start()
    return t


def to_series(nws):
    # Delegate to pure implementation that maps MHz widths to channel steps
    return series_from_networks(nws)


def update(window, supported_bands):
    if is_closing:
        return
    if scanner_pause_event.is_set():
        return

    try:
        # If there are multiple queued updates, take the most recent snapshot
        name, nws = update_queue.get_nowait()
        while True:
            try:
                name, nws = update_queue.get_nowait()
            except queue.Empty:
                break

        window.set_title(name)

        if supported_bands["24"]:
            nws24 = filter(lambda x: x.channel.channel_band == CHANNEL_BAND_24, nws)
            nws24 = sorted(nws24, key=lambda x: x.channel.channel_number)
            series24 = to_series(nws24)
            series_json24 = json.dumps(series24)
            # window.evaluate_js("window.chart24.updateSeries({})".format(series_json24))
            window.evaluate_js(
                "window.updateChart('{}',{})".format("24", series_json24)
            )

        if supported_bands["5"]:
            nws5 = filter(lambda x: x.channel.channel_band == CHANNEL_BAND_5, nws)
            nws5 = sorted(nws5, key=lambda x: x.channel.channel_number)
            series5 = to_series(nws5)
            series_json5 = json.dumps(series5)
            # window.evaluate_js("window.chart5.updateSeries({})".format(series_json5))
            window.evaluate_js("window.updateChart('{}',{})".format("5", series_json5))

        if supported_bands["6"]:
            nws6 = filter(lambda x: x.channel.channel_band == CHANNEL_BAND_6, nws)
            nws6 = sorted(nws6, key=lambda x: x.channel.channel_number)
            series6 = to_series(nws6)
            series_json6 = json.dumps(series6)
            # window.evaluate_js("window.chart6.updateSeries({})".format(series_json6))
            window.evaluate_js("window.updateChart('{}',{})".format("6", series_json6))

    except queue.Empty:
        # nothing to do this tick
        pass


def setup_client(window):
    supported_bands = get_supported_bands()
    window.evaluate_js("window.init({})".format(json.dumps(supported_bands)))


def startup(window):
    # Request location permission now that NSApplication's run loop is running.
    # This must happen here (not in main()) so macOS can show the system prompt.
    os_version = AppKit.NSAppKitVersionNumber
    if os_version > AppKit.NSAppKitVersionNumber13_1:
        request_location_permission_async()

    # configure and start background scanner (fixed interval)
    interval_ms = 3000
    global scanner_thread
    if scanner_thread is None:
        scanner_thread = start_scanner(interval_ms)

    supported_bands = get_supported_bands()
    # UI update loop
    while not is_closing:
        update(window, supported_bands)
        sleep(0.3)


def on_closing():
    global is_closing
    is_closing = True


class LocationManagerDelegate(AppKit.NSObject):
    def locationManagerDidChangeAuthorization_(self, manager):
        status = manager.authorizationStatus()
        if status == CoreLocation.kCLAuthorizationStatusDenied:
            self.show_dialog()

    def show_dialog(self):
        alert = AppKit.NSAlert.alloc().init()
        alert.setMessageText_("Location permission required")
        alert.setInformativeText_(
            "On macOS 14 Sonoma and later, Location permission is required to read Wi-Fi SSIDs.\n\n"
            "Please open System Settings → Privacy & Security → Location Services "
            "and enable access for this app (Python / Terminal)."
        )
        alert.addButtonWithTitle_("Open Privacy Settings")
        alert.addButtonWithTitle_("Ignore")
        alert.addButtonWithTitle_("Quit")
        response = alert.runModal()
        if response == AppKit.NSAlertFirstButtonReturn:
            AppKit.NSWorkspace.sharedWorkspace().openURL_(
                Foundation.NSURL.URLWithString_(
                    "x-apple.systempreferences:com.apple.preference.security?Privacy_LocationServices"
                )
            )
        elif response == AppKit.NSAlertSecondButtonReturn:
            pass
        else:
            AppKit.NSApplication.sharedApplication().terminate_(None)


class Api:
    def pause_scan(self):
        scanner_pause_event.set()
        return {"paused": True}

    def resume_scan(self):
        scanner_pause_event.clear()
        return {"paused": False}

    def get_scan_state(self):
        return {"paused": scanner_pause_event.is_set()}


_location_manager = None  # held alive for the process lifetime
_location_delegate = None


class _MainThreadRunner(AppKit.NSObject):
    """Trampoline that lets a background thread dispatch a call onto the main thread."""

    _target = None

    def run_(self, _):
        if self._target:
            self._target()


def _request_location_on_main_thread():
    """Must be called on the main thread (NSApplication run loop already running)."""
    global _location_manager, _location_delegate

    _location_manager = CoreLocation.CLLocationManager.alloc().init().retain()
    current_status = _location_manager.authorizationStatus()
    logger.debug("location auth status: %s", current_status)

    _location_delegate = LocationManagerDelegate.alloc().init().retain()
    _location_manager.setDelegate_(_location_delegate)

    if current_status in [
        CoreLocation.kCLAuthorizationStatusAuthorizedAlways,
        CoreLocation.kCLAuthorizationStatusAuthorizedWhenInUse,
    ]:
        return

    if current_status == CoreLocation.kCLAuthorizationStatusDenied:
        _location_delegate.show_dialog()
        return

    # NotDetermined — ask for permission. NSApplication's run loop is already
    # running at this point so macOS will deliver the system prompt and call
    # the delegate automatically; no manual run loop spinning needed.
    _location_manager.requestWhenInUseAuthorization()
    _location_manager.startUpdatingLocation()


def request_location_permission_async():
    """Schedule the location permission request on the main thread.

    Called from the background startup thread after webview (NSApplication)
    has started. CLLocationManager requires the main run loop to be running
    before it can show the system permission dialog or fire delegate callbacks.
    """
    runner = _MainThreadRunner.alloc().init()
    runner._target = _request_location_on_main_thread
    runner.performSelectorOnMainThread_withObject_waitUntilDone_(
        "run:", None, False
    )


def main():
    logging.basicConfig(level=logging.DEBUG)

    # Bring the app to the foreground
    AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)

    index_html = os.path.join(os.path.dirname(__file__), "view/index.html")
    window = webview.create_window("Tiny Wi-Fi Analyzer", index_html, js_api=Api())
    window.events.closing += on_closing
    window.events.loaded += setup_client
    webview.start(startup, window, debug=True)


if __name__ == "__main__":
    main()
