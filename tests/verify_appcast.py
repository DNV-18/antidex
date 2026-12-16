"""Check the published artifact metadata and return the DMG signature for sign_update."""
import plistlib
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def verify(feed, dmg):
    with (Path(__file__).resolve().parents[1] / "mac/Info.plist").open("rb") as source:
        info = plistlib.load(source)
    version = info["CFBundleShortVersionString"]
    sparkle = "{http://www.andymatuschak.org/xml-namespaces/sparkle}"
    channel = ET.parse(feed).find("channel")
    assert channel.findtext(sparkle + "bundleIdentifier") == info["CFBundleIdentifier"]
    item, = channel.findall("item")
    assert item.findtext(sparkle + "version") == info["CFBundleVersion"]
    assert item.findtext(sparkle + "shortVersionString") == version
    assert item.findtext(sparkle + "minimumSystemVersion") == info["LSMinimumSystemVersion"]
    enclosure, = item.findall("enclosure")
    assert dmg.name == f"Antidex-{version}.dmg"
    assert enclosure.get("url") == f"https://github.com/DNV-18/antidex/releases/download/v{version}/{dmg.name}"
    assert int(enclosure.get("length")) == dmg.stat().st_size
    return enclosure.attrib[sparkle + "edSignature"]


if __name__ == "__main__":
    print(verify(Path(sys.argv[1]), Path(sys.argv[2])))
