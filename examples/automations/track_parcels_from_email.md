# Track DHL parcels from e-mail

[`track_parcels_from_email.yaml`](track_parcels_from_email.yaml) reads the tracking
code out of DHL's notification mails and calls `dhl.track_parcel`.

## Setup

1. Add Home Assistant's core **IMAP** integration for your mailbox (Gmail needs
   an [app password](https://myaccount.google.com/apppasswords)).
2. In its options enable **text** under *message data*, raise the maximum
   message size, and scope the **search** to DHL's sender, e.g.
   `UnSeen UnDeleted FROM "dhl.com"`. IMAP access covers the whole mailbox, so
   keep the search narrow.
3. Create an automation from the YAML and replace
   `notify.mobile_app_your_phone` (or delete that action).

## What it matches

Only mails whose sender contains `dhl`, and only these codes:

- DHL Parcel barcodes: `3S…`, `JJD…`, `CR…`/`LX…`
- 20-digit DHL Paket numbers starting with `00340`
- DHL Express air waybills: 10 digits that do not start with 0 and pass the
  Express check digit (first nine digits modulo 7 = last digit)

An Express code refreshes roughly every 40 minutes, so it can show `unknown`
for a while after it is added.
