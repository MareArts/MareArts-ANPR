"""HTTPS receiver requiring X-MareArts-Webhook-Secret."""

from webhook_receiver import run

if __name__ == '__main__':
    run(tls=True, authenticated=True)
