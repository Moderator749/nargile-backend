"""Customer e-mail carries the support mailbox: Reply-To on both transports,
and the shop's own address (not a placeholder) in the footer."""

from app.core.config import settings
from app.services import mailer
from app.services.notify.drivers import resend_message


def test_smtp_message_replies_to_support():
    msg = mailer._build(mailer.Mail(to="a@example.com", subject="s", text="t", html="<p>t</p>"))
    assert msg["Reply-To"] == settings.MAIL_REPLY_TO == "destek@nargilemalzemesi.com"


def test_resend_message_replies_to_support():
    assert resend_message("a@example.com", "s", "t", "<p>t</p>")["reply_to"] == "destek@nargilemalzemesi.com"


def test_published_contacts_are_the_shops():
    assert settings.SHOP_SUPPORT_EMAIL == "destek@nargilemalzemesi.com"
    assert settings.SHOP_SUPPORT_PHONE == "0212 553 05 92"
