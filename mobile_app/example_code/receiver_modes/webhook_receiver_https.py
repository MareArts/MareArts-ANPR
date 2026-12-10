"""HTTPS receiver with a certificate trusted by the phone."""

from webhook_receiver import run

if __name__ == '__main__':
    run(tls=True)
