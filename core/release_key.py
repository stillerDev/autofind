"""The release signing key pinned into this build.

`tools/sign_release.py --generate` writes the private half outside the repo
and prints the base64 public half to paste here. An empty string means this
build cannot verify a release signature; the updater then says so instead of
pretending the checksum file is authenticated.
"""

PUBLIC_KEY_B64 = "phPUkTlBBkfseV/8+ngodCMBefYtz3lpF+Y/I5qcga8="
