FLEXX CLOUD
  pip install -r requirements.txt
  python app.py
User login : /login   -> Log in / Sign up with email + password (or Google, or a registration code)
             Landing page asks every signed-out visitor to sign up / log in on EVERY click.
             /dashboard, wallet, plans and all /api/ routes need a login.
Admin      : /flexx   (PIN 2468 by default - change it in Security & API)
Admin tabs : Codes / Users (list, ban, extend, edit) / Banned (unban, reason, extend)
Old users.json is auto-converted to registration codes on first start.
Run as a single process (scripts are tracked in memory).

Free plan: any plan with AMOUNT = 0 (and days/servers set) activates instantly on click,
  no payment. Landing page -> creates a new panel + shows the registration code
  (1 per connection per plan period). Dashboard -> applies it to the logged-in panel (once).

Payment gateway (new):
  1. In /flexx -> Payments, fill Brand Key, API URL, Gateway URL, Verify URL, Save.
     (Only API URL, e.g. https://pay.emonpay.xyz/api, is enough: Gateway URL =
     API URL/checkout-v2 and Verify URL = API URL/verify-payment are auto-filled.)
     The brand key is sent as RT-UDDOKTAPAY-API-KEY header (UddoktaPay/EmonPay style).
  2. In /flexx -> Site & Landing -> each plan, set AMOUNT (0 = not sold
     online), DAYS, SERVERS, RAM MB, DISK MB, CPU % - these are what get
     applied automatically after a successful payment.
  3. "Buy Now" (landing page or dashboard) creates a payment link via the
     gateway, redirects the buyer, and /pay/callback verifies + activates
     the plan immediately, showing/keeping their registration code.
  4. If your gateway's API field names differ from the common
     brand_key/amount/trx_id/redirect_url convention, edit
     gateway_create_payment() / gateway_verify_payment() in app.py.
  5. Safety net: /flexx -> Payments has a "Mark paid" button to activate
     a pending payment by hand if auto-verification doesn't match your
     gateway's response format.

If you ever see "Internal Server Error": the full reason is printed in the terminal
(where you ran python app.py) and saved in error.log - send me the last lines.
Updating: replace app.py and templates/ only. Keep data.json and bots/.

Start with:  bash start.sh   (kills any old copy, then runs THIS folder)
Check build: open localhost:5000/healthz -> must say build B10.


--- B11 additions ---
* Email + password accounts (sign up, log in, change password, recent-login list). Admin can set a user's
  password from Users -> key button.
* Wallet: Add money by (a) online gateway, (b) MANUAL payment (bKash/Nagad/Rocket: user sends money, submits
  sender number + TrxID, admin approves in /flexx -> Manual Pay), (c) redeem code.
* Plans: pay from wallet, online, or manually. New accounts have no plan until they buy one (servers locked).
* In-app notifications (bell) + admin broadcast. Admin dashboard: money-in today/7d/total + 7-day chart.
* Admin -> Manual Pay: set method numbers (empty number = hidden), instructions, approve / reject.
* New violet-rose premium theme on every page.
Build check: /healthz must say build B11.

* Speed: pip install is skipped when requirements.txt did not change; faster stop/restart, uploads (parallel + 8MB chunks), live console polling.
