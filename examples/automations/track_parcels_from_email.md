# Track DHL Express parcels from e-mail

[`track_parcels_from_email.yaml`](track_parcels_from_email.yaml) reads the air
waybill number out of DHL's notification mails and calls `dhl.track_parcel`.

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

Only mails whose sender contains `dhl`, and only 10-digit numbers that do not
start with 0 and pass the Express check digit (first nine digits modulo 7 =
last digit). Other DHL number formats are not matched.
