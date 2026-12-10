"""HTTP receiver for a trusted local network."""

from webhook_receiver import run

if __name__ == '__main__':
    run(tls=False)
