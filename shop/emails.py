import logging

import requests
from django.conf import settings

logger = logging.getLogger(__name__)


def send_telegram(message, raise_on_failure=False):
    """Send a Telegram notification to the admin.

    Swallows its own failures by default -- best-effort, since a Telegram
    outage must never break whatever primary action (an order, a low-stock
    signal, a queue-failure alert) triggered this notification. Pass
    raise_on_failure=True for the rare caller where sending this message
    successfully IS the entire point of the request, not a side effect of
    it -- PosQueueDismissedReportView (api/views.py) is the one example:
    dismissing an offline sale-queue entry destroys its only server-side
    trace, so the caller needs to know definitively whether this report
    actually reached Telegram, not have the request "succeed" either way."""
    if not getattr(settings, 'TELEGRAM_BOT_TOKEN', None) or not getattr(settings, 'TELEGRAM_CHAT_ID', None):
        # Unconfigured (local dev, tests, a deploy without Telegram): don't
        # POST to a botNone URL and eat the timeout on every order/signup.
        if raise_on_failure:
            raise RuntimeError('Telegram is not configured (TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID unset).')
        return
    try:
        token = settings.TELEGRAM_BOT_TOKEN
        chat_id = settings.TELEGRAM_CHAT_ID
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        response = requests.post(url, data={
            'chat_id': chat_id,
            'text': message,
            'parse_mode': 'HTML',
        }, timeout=5)
        response.raise_for_status()
    except Exception:
        if raise_on_failure:
            raise


def send_resend_email(to, subject, body):
    """Send an email via Resend API."""
    if not getattr(settings, 'RESEND_API_KEY', None):
        # Unconfigured: skip instead of POSTing with "Bearer None" and
        # eating the 10s timeout synchronously in the caller's request.
        logger.warning('send_resend_email: RESEND_API_KEY unset, skipping email to %s', to)
        return
    try:
        response = requests.post(
            'https://api.resend.com/emails',
            headers={
                'Authorization': f'Bearer {settings.RESEND_API_KEY}',
                'Content-Type': 'application/json',
            },
            json={
                'from': 'Angan Baari <orders@anganbaari.com>',
                'to': [to],
                'subject': subject,
                'text': body,
            },
            timeout=10,
        )
        if not response.ok:
            logger.warning(
                'send_resend_email: Resend API rejected email to %s (status %s): %s',
                to, response.status_code, response.text,
            )
    except Exception:
        logger.warning('send_resend_email: failed to send email to %s', to, exc_info=True)


def send_newsletter_campaign(subject, body, subscribers):
    """Send a one-off newsletter campaign to a list/queryset of
    NewsletterSubscriber objects, using Resend's batch endpoint (up to 100
    emails per API call, so large lists are sent in chunks). Each email is
    personalized with the subscriber's name and ends with a real,
    subscriber-specific unsubscribe link. Returns the number of subscribers
    the campaign was submitted for."""
    if not getattr(settings, 'RESEND_API_KEY', None):
        logger.warning('send_newsletter_campaign: RESEND_API_KEY unset, skipping campaign')
        return 0
    subscribers = list(subscribers)
    sent_count = 0
    BATCH_SIZE = 100

    for i in range(0, len(subscribers), BATCH_SIZE):
        chunk = subscribers[i:i + BATCH_SIZE]
        payload = []

        for subscriber in chunk:
            unsubscribe_link = f"https://anganbaari.pythonanywhere.com/newsletter/unsubscribe/{subscriber.unsubscribe_token}/"
            greeting = f"नमस्ते {subscriber.name}! 🌿" if subscriber.name else "नमस्ते! 🌿"

            full_body = f"""{greeting}

{body}

━━━━━━━━━━━━━━━━━━━━━━
📱 Order via WhatsApp:
https://wa.me/9779821497981

With love,
Angan Baari Team 🌱
Bhulka Danda, Rupandehi, Nepal

━━━━━━━━━━━━━━━━━━━━━━
No longer want these emails? Unsubscribe here:
{unsubscribe_link}"""

            payload.append({
                'from': 'Angan Baari <orders@anganbaari.com>',
                'to': [subscriber.email],
                'subject': subject,
                'text': full_body,
            })

        try:
            response = requests.post(
                'https://api.resend.com/emails/batch',
                headers={
                    'Authorization': f'Bearer {settings.RESEND_API_KEY}',
                    'Content-Type': 'application/json',
                },
                json=payload,
                timeout=20,
            )
            if response.status_code < 400:
                sent_count += len(chunk)
        except Exception:
            pass

    return sent_count


def send_order_received_email(order):
    cancel_link = f"https://anganbaari.pythonanywhere.com/cancel/{order.cancel_token}/"

    # Telegram notification to admin
    send_telegram(f"""🆕 <b>New Order Received!</b>

━━━━━━━━━━━━━━━━━━━━
📦 <b>ORDER DETAILS</b>
━━━━━━━━━━━━━━━━━━━━
Order No  : <b>{order.order_number}</b>
Customer  : {order.name}
Phone     : {order.phone}
Product   : {order.product_interest}
Address   : {order.address}
Message   : {order.message or 'None'}
━━━━━━━━━━━━━━━━━━━━
🔗 Admin: https://anganbaari.pythonanywhere.com/admin/shop/productorder/""")

    # Email to customer
    if order.email:
        send_resend_email(
            to=order.email,
            subject='✅ Order Received — Angan Baari | आँगन बारी',
            body=f'''नमस्ते {order.name}! 🌿

Thank you for ordering from Angan Baari (आँगन बारी)!

Your order has been received and is currently PENDING confirmation.
We will confirm your order shortly.

━━━━━━━━━━━━━━━━━━━━━━
📦 ORDER DETAILS
━━━━━━━━━━━━━━━━━━━━━━
Order No  : {order.order_number}
Product   : {order.product_interest}
Address   : {order.address}
Message   : {order.message or 'None'}
━━━━━━━━━━━━━━━━━━━━━━

⚠️ Need to cancel? You can cancel within 30 minutes:
{cancel_link}

📱 Questions? WhatsApp us:
https://wa.me/9779821497981

With love,
Angan Baari Team 🌱
Bhulka Danda, Rupandehi, Nepal'''
        )

    # Email to admin
    send_resend_email(
        to='anganbaari@gmail.com',
        subject=f'🆕 New Order from {order.name} — Angan Baari',
        body=f'''New order received!

━━━━━━━━━━━━━━━━━━━━━━
📦 ORDER DETAILS
━━━━━━━━━━━━━━━━━━━━━━
Order No  : {order.order_number}
Customer  : {order.name}
Email     : {order.email}
Phone     : {order.phone}
Product   : {order.product_interest}
Address   : {order.address}
Message   : {order.message or 'None'}
Ordered at: {order.ordered_at}
━━━━━━━━━━━━━━━━━━━━━━

Go to admin panel to confirm:
https://anganbaari.pythonanywhere.com/admin/shop/productorder/'''
    )


def send_order_confirmed_email(order):
    send_telegram(f"""✅ <b>Order Confirmed!</b>

Order No  : <b>{order.order_number}</b>
Customer  : {order.name}
Phone     : {order.phone}
Product   : {order.product_interest}""")

    if order.email:
        send_resend_email(
            to=order.email,
            subject='🎉 Order Confirmed — Angan Baari | आँगन बारी',
            body=f'''नमस्ते {order.name}! 🌿

Great news! Your order has been CONFIRMED and is on the way!

━━━━━━━━━━━━━━━━━━━━━━
📦 ORDER DETAILS
━━━━━━━━━━━━━━━━━━━━━━
Order No  : {order.order_number}
Product   : {order.product_interest}
Address   : {order.address}
Status    : ✅ Confirmed — On the way!
━━━━━━━━━━━━━━━━━━━━━━

Expected delivery: 2-3.5 hours after confirmation.

📱 Track your order via WhatsApp:
https://wa.me/9779821497981

With love,
Angan Baari Team 🌱
Bhulka Danda, Rupandehi, Nepal'''
        )


def send_order_delivered_email(order):
    send_telegram(f"""🏡 <b>Order Delivered!</b>

Order No  : <b>{order.order_number}</b>
Customer  : {order.name}
Phone     : {order.phone}
Product   : {order.product_interest}
Address   : {order.address}""")

    if order.email:
        send_resend_email(
            to=order.email,
            subject='🏡 Order Delivered — Angan Baari | आँगन बारी',
            body=f'''नमस्ते {order.name}! 🌿

Your order has been DELIVERED!

━━━━━━━━━━━━━━━━━━━━━━
📦 ORDER DETAILS
━━━━━━━━━━━━━━━━━━━━━━
Order No  : {order.order_number}
Product   : {order.product_interest}
Address   : {order.address}
Status    : 🏡 Delivered!
━━━━━━━━━━━━━━━━━━━━━━

Thank you for choosing Angan Baari!
We hope you enjoy your fresh organic products. 🌱

Please share your feedback:
https://anganbaari.pythonanywhere.com

With love,
Angan Baari Team 🌱
Bhulka Danda, Rupandehi, Nepal'''
        )

    send_resend_email(
        to='anganbaari@gmail.com',
        subject=f'✅ Order Delivered to {order.name} — Angan Baari',
        body=f'''Order has been delivered!

━━━━━━━━━━━━━━━━━━━━━━
📦 DELIVERY DETAILS
━━━━━━━━━━━━━━━━━━━━━━
Order No  : {order.order_number}
Customer  : {order.name}
Email     : {order.email}
Phone     : {order.phone}
Product   : {order.product_interest}
Address   : {order.address}
━━━━━━━━━━━━━━━━━━━━━━

This order is now complete! ✅'''
    )


def send_order_cancelled_email(order):
    send_telegram(f"""❌ <b>Order Cancelled!</b>

Order No  : <b>{order.order_number}</b>
Customer  : {order.name}
Phone     : {order.phone}
Product   : {order.product_interest}""")

    if order.email:
        send_resend_email(
            to=order.email,
            subject='❌ Order Cancelled — Angan Baari | आँगन बारी',
            body=f'''नमस्ते {order.name}! 🌿

Your order has been CANCELLED successfully.

━━━━━━━━━━━━━━━━━━━━━━
📦 CANCELLED ORDER
━━━━━━━━━━━━━━━━━━━━━━
Order No  : {order.order_number}
Product   : {order.product_interest}
Status    : ❌ Cancelled
━━━━━━━━━━━━━━━━━━━━━━

Want to place a new order?
https://anganbaari.pythonanywhere.com

📱 Questions? WhatsApp us:
https://wa.me/9779821497981

With love,
Angan Baari Team 🌱
Bhulka Danda, Rupandehi, Nepal'''
        )

    send_resend_email(
        to='anganbaari@gmail.com',
        subject=f'❌ Order Cancelled by {order.name} — Angan Baari',
        body=f'''Order has been cancelled by customer!

━━━━━━━━━━━━━━━━━━━━━━
❌ CANCELLED ORDER
━━━━━━━━━━━━━━━━━━━━━━
Order No  : {order.order_number}
Customer  : {order.name}
Email     : {order.email}
Phone     : {order.phone}
Product   : {order.product_interest}
━━━━━━━━━━━━━━━━━━━━━━'''
    )