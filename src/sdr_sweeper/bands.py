# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""US frequency allocations, used to put a likely name on a signal.

These ranges are approximate and only a hint: a signal in the "433 MHz ISM"
range is probably a sensor or remote, but nothing here proves it. The narrowest
matching range wins, so specific entries (ADS-B) override broad ones (aviation).
"""

from __future__ import annotations

MHZ = 1_000_000

# (low MHz, high MHz, label)
US_BANDS: tuple[tuple[float, float, str], ...] = (
    (26.965, 27.405, "CB radio"),
    (28.0, 29.7, "Amateur 10 m"),
    (50.0, 54.0, "Amateur 6 m"),
    (54.0, 88.0, "VHF-Lo TV (ch 2-6)"),
    (88.0, 108.0, "FM broadcast"),
    (108.0, 118.0, "Aviation navigation (VOR/ILS)"),
    (118.0, 137.0, "Aviation voice (AM)"),
    (137.0, 138.0, "Weather satellites (NOAA/Meteor)"),
    (138.0, 144.0, "Federal/military land mobile"),
    (144.0, 148.0, "Amateur 2 m"),
    (150.8, 174.0, "VHF land mobile (business, public safety)"),
    (152.0, 153.0, "VHF paging"),
    (156.0, 162.025, "Marine VHF"),
    (161.95, 162.05, "AIS ship tracking"),
    (162.4, 162.55, "NOAA Weather Radio"),
    (174.0, 216.0, "VHF-Hi TV (ch 7-13)"),
    (222.0, 225.0, "Amateur 1.25 m"),
    (225.0, 400.0, "Military aviation (UHF AM)"),
    (314.0, 316.0, "315 MHz devices (key fobs, TPMS, remotes)"),
    (344.5, 345.5, "345 MHz security sensors"),
    (389.5, 390.5, "390 MHz garage/gate openers"),
    (400.0, 406.0, "Radiosondes (weather balloons)"),
    (406.0, 406.1, "Emergency beacons (EPIRB/PLB)"),
    (420.0, 450.0, "Amateur 70 cm"),
    (433.05, 434.79, "433 MHz ISM (sensors, remotes)"),
    (450.0, 470.0, "UHF land mobile (business, public safety)"),
    (462.5, 462.75, "FRS/GMRS walkie-talkies"),
    (467.55, 467.725, "FRS/GMRS walkie-talkies"),
    (470.0, 608.0, "UHF TV (ch 14-36)"),
    (617.0, 652.0, "600 MHz cellular downlink"),
    (663.0, 698.0, "600 MHz cellular uplink (phones)"),
    (698.0, 806.0, "700 MHz cellular / FirstNet"),
    (806.0, 824.0, "800 MHz public safety / SMR (mobile)"),
    (824.0, 849.0, "850 MHz cellular uplink (phones)"),
    (851.0, 869.0, "800 MHz public safety trunking"),
    (869.0, 894.0, "850 MHz cellular downlink"),
    (902.0, 928.0, "902-928 MHz ISM (LoRa, smart meters, sensors)"),
    (929.0, 932.0, "Paging (POCSAG/FLEX)"),
    (960.0, 1215.0, "Aeronautical navigation (DME/TACAN)"),
    (1029.0, 1031.0, "Secondary radar interrogation (1030)"),
    (1089.0, 1091.0, "ADS-B / Mode S aircraft (1090)"),
    (1215.0, 1240.0, "GNSS L2"),
    (1240.0, 1300.0, "Amateur 23 cm"),
    (1300.0, 1350.0, "Air traffic radar"),
    (1525.0, 1559.0, "L-band satellite downlink (Inmarsat)"),
    (1559.0, 1610.0, "GNSS (GPS L1, Galileo, GLONASS)"),
    (1616.0, 1626.5, "Iridium satellite phones"),
    (1675.0, 1710.0, "Weather satellites (GOES/HRPT)"),
)


def label(freq_hz: float) -> str | None:
    """Return the narrowest US allocation containing ``freq_hz``, if any."""
    mhz = freq_hz / MHZ
    matches = [(hi - lo, name) for lo, hi, name in US_BANDS if lo <= mhz <= hi]
    return min(matches)[1] if matches else None
