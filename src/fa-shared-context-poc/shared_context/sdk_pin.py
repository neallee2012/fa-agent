"""The one Copilot SDK and runtime release FA runs; models, checks and the image path read it from here.

Changing it alone keeps the Hosted state profile (ADR-0009 M11): sent material names ``WIRE_RELEASE``, and each saved
record names the pair that wrote it. Files that cannot import this module are held to it by tests: the Dockerfile and deploy JSON by ``test_sdk_pin.py``, requirements-hosted.txt by ``test_adapters.py``.

The release is a platform fact, not part of what an owner approves (Neal 2026-11-02): saved records keep the release
they were written with, and this build reads every release in ``KNOWN_RELEASES`` (CTX-03 §4).
"""
from typing import Literal, get_args

SdkVersion = Literal["2.0.16"]
RuntimeVersion = Literal["1.0.129"]
SDK_DISTRIBUTION = "microsoft-copilot-sdk"  # "github-copilot-sdk" through 1.0.x; both install ``copilot``
SDK_VERSION: SdkVersion = get_args(SdkVersion)[0]
RUNTIME_VERSION: RuntimeVersion = get_args(RuntimeVersion)[0]
RUNTIME_PATH = f"/opt/copilot/{RUNTIME_VERSION}/prebuilds/linux-x64/copilot-runtime"

# Other (sdk, runtime) pairs this build reads; add one only with a test that this runtime resumes its saved state
# (test_*_cross_version_native).
OLDER_RELEASES: tuple[tuple[str, str], ...] = (("1.0.13", "1.0.83"), ("1.0.26", "1.0.103"), ("1.0.34", "1.0.112"))
KNOWN_RELEASES = ((SDK_VERSION, RUNTIME_VERSION), *OLDER_RELEASES)
# Saved records validate against these, so a record written by a known earlier release still parses.
KnownSdkVersion = Literal[tuple(sdk for sdk, _ in KNOWN_RELEASES)]
KnownRuntimeVersion = Literal[tuple(runtime for _, runtime in KNOWN_RELEASES)]
# ADR-0009 M11 C1: the pair API-written material names (``native_responses_wire.SENT_RELEASE``), frozen so a pin change
# keeps every submit digest and every v3 image's Literal check; never leaves KNOWN_RELEASES.
WIRE_RELEASE = ("1.0.26", "1.0.103")
# The pair each state profile's sent material names. Plain strings, since this module imports nothing of FA's;
# ``test_sdk_pin`` holds the keys to ``native_responses_wire``'s constants.
PROFILE_RELEASES = {"foundry-native-v2": OLDER_RELEASES[0], "foundry-native-v3": WIRE_RELEASE}
# ADR-0009 §3 (c): the Hosted definition ENVs naming the pair its image runs ("<sdk>/<runtime>") and every pair whose
# saved state it reads (comma-separated). Sync writes both where it writes the image; the image refuses to start under
# a declaration that is not its own, so the API may trust them.
RELEASE_ENV, READS_ENV = "FA_SDK_RELEASE", "FA_SDK_READS"
PINNED_RELEASE_TEXT = f"{SDK_VERSION}/{RUNTIME_VERSION}"
READS_TEXT = ",".join("/".join(pair) for pair in KNOWN_RELEASES)


def declared_releases(image: str) -> dict[str, str]:
    """What sync writes with ``image``. ``READS_ENV`` names the image it speaks for: a build from before that ENV copies
    it onto its own image unchanged, and must not be taken to read what this build reads."""
    return {RELEASE_ENV: PINNED_RELEASE_TEXT, READS_ENV: f"{image}={READS_TEXT}"}


# Every v3 version published before the declaration existed (stage 40-43) runs this pair; fixed, not the pin.
UNDECLARED_RELEASE = ("1.0.26", "1.0.103")
# What versions published before ``READS_ENV`` existed ran, in release order: each reads its own pair and those before
# it. History, so it never grows: every later version declares what it reads.
RELEASES_BEFORE_READS = (("1.0.13", "1.0.83"), UNDECLARED_RELEASE, ("1.0.34", "1.0.112"))
