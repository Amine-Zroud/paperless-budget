---
title: "Supermarket receipts: Lidl comes from its app interface, Colruyt and Delhaize from e-mails"
author: Amine
date: 2026-12-01
branch: main
id: l-8b80bc7b
scope: repo
status: active
src: agent
touches:
  - ".env.example"
  - README.de.md
  - README.md
  - app/auth.py
  - app/bank.py
  - app/i18n.py
  - app/main.py
  - app/static/app.js
  - app/static/index.html
  - app/static/locales/de.js
---

## Decided
- Lidl is fetched from the unofficial Lidl Plus interface: sign in once in the browser, paste the callback address back, the app keeps and rotates the token.
- Colruyt and Delhaize are read from e-receipts that Paperless already ingests by mail; the app only reads the document and sets amount and tags.
- Every receipt ends up as a normal Paperless document so budget and bank matching need no changes. Article lines are kept in the app database.
- Why: no chain has an official interface; the user chose robustness over full automation.

In the code: app/receipts.py (readers), app/lidlplus.py, app/receipts_api.py
- Belfius comes in as monthly PDF statements uploaded from the app, because connecting it through Open Banking fails on the bank's side.
- A statement counts as correct only when its transactions add up to the closing balance.
- The statement's account is registered as one of the user's own. Only the first time, earlier open transfers to or from it are ignored.
- The user wants transfers to their second Belfius account (the shared one) counted as spending, so it is not registered as own.

In the code: app/bank_belfius.py, app/statements_api.py, add_statement_account in app/main.py

## Tried and ruled out
- Colruyt through the Xtra web interface: the public clients found only show a "last ticket" call without history, it sits behind bot protection and needs a hand-copied session cookie.
- E-mail + password login stored in settings: captcha and two-factor codes break it.

## Watch out
- The readers and the Lidl ticket field names were written without any real sample. Expect to adjust them once real receipts exist.
- Sign-in tokens must stay out of the settings table, because the settings endpoint is sent to the browser.
- A changed document date is only written back when it is at most a week before the document date, to avoid trusting a misread date.
- Lidl answered `invalid_grant` when the token from a fresh sign-in was renewed straight away. The client now uses the sign-in access token and renews only after expiry. Whether renewal works after expiry is not yet confirmed.
- Any transaction text that names one of the own accounts is treated as an internal transfer. Incoming Belfius payments name the receiving account, so it must be stripped from the text or salary and all other income vanish from the budget.
- Once Open Banking works for Belfius, set the "ignore before" date on that account, otherwise transactions are counted twice.
- Only French statements are covered.
