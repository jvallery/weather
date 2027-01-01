# FFmpeg distribution and build recipe

This recipe pins FFmpeg **9.0.2** from <https://ffmpeg.org/releases/ffmpeg-9.0.2.tar.xz>.
SHA-256: `8c3850283eb25fa026482078a04051e0be17347b09ef81a0849bec15a96e002e`.
The release archive was downloaded and hashed before this recipe was committed.
`Dockerfile.app` verifies this hash before extraction. It never compiles on a workstation.

Configure flags: `--prefix=/opt/ffmpeg --enable-gpl --enable-libx264 --disable-debug --disable-doc --disable-ffplay`.
No nonfree components are enabled. The compiler and x264 dependency closure comes from the fixed
Debian 13 trixie snapshot `20261221T120000Z` (moved for the Python 3.14.11 base, whose glibc is newer than the 20261117 snapshot holds; weather#289 chose trixie); its package versions and the configure output must be
retained in the in-cluster build log. The amd64 runtime copies libx264 from that same build stage.

Enabling libx264 makes the resulting FFmpeg distribution GPL, separate from Weather's MIT source.
Every distributed image includes the FFmpeg license files, Weather notices, this recipe, and the
upstream source URL/checksum. When distributing the binary, provide the exact corresponding FFmpeg
source archive and the Debian libx264 source package from the pinned snapshot, including any patches,
configuration and build instructions; preserve GPL notices. Do not represent the image as MIT-only.
The source is unmodified. No application source is copied from FFmpeg or x264.

Issue #2 owns actual in-cluster compilation, executable/capability probes, SBOM generation,
archive custody and egress-denied startup verification. A committed Dockerfile proves none of those.

The compiler stage uses main, trixie-updates and trixie-security from the same fixed
Debian snapshot date. All three suites are needed because the digest-pinned Python base
already includes security updates; main alone can require an older exact-version dependency
(for example perl versus perl-base), causing apt to fail before compilation.

## Consumers

The streaming renderer (`app/weather/pipeline/`, #15) runs this FFmpeg for the intra-only mezzanine blocks, the native, web and mobile renditions, frame decoding for validation, and poster extraction. WebP posters come from Pillow, because this build has no WebP encoder. Record the FFmpeg version string with every render result (`RenderResult` and the sidecar `mezzanine_builds`).

The AI worker (`app/weather/ai/media.py`) also runs FFmpeg to decode and scale selected video frames for analysis.
