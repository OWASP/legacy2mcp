# TN3270 fixtures

`tk4_menu.json` holds the records that paint the TSO applications menu of
TK4- (MVS 3.8j, a public-domain system) on Hercules 3.13, captured from a local
container with the `s3270` client at 24x80.

Only host-to-client records are kept, each ending in the telnet end-of-record
mark. The user id on the screen was replaced with `USER01` (same length, so
no screen address moves). No password is in the capture.
