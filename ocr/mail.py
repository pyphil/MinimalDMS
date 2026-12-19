"""E-mail drafts with documents as attachments.

A browser can't hand over attachments to the mail program. Instead the user
downloads a draft (.eml), which the mail program opens.
"""
import os
from email.header import Header
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.policy import compat32

# The whole draft is created in memory. Most mail servers accept less anyway.
MAX_SIZE = 50 * 1024 * 1024


class DraftTooLarge(Exception):
    pass


def create_draft(documents):
    """Return the content of an .eml file with the PDF files of the documents."""
    if sum(os.path.getsize(document.path) for document in documents) > MAX_SIZE:
        raise DraftTooLarge
    if len(documents) == 1:
        # line breaks are not allowed in a header
        subject = ' '.join(documents[0].name.split())
    else:
        subject = f'{len(documents)} Dokumente'

    message = MIMEMultipart()
    # Outlook opens the message as a draft which can be sent. There is no
    # sender, so Outlook uses the account of the user.
    message['X-Unsent'] = '1'
    message['Subject'] = Header(subject, 'utf-8')
    # HTML, because Outlook would otherwise switch to plain text for the whole message
    message.attach(MIMEText('<html><body><p>&nbsp;</p></body></html>', 'html', 'utf-8'))
    for document in documents:
        with open(document.path, 'rb') as f:
            attachment = MIMEApplication(f.read(), 'pdf')
        # the standard for names with umlauts is the one in Content-Disposition,
        # older mail programs only know the one in Content-Type
        attachment.replace_header(
            'Content-Type', f'application/pdf; name="{Header(document.filename, "utf-8", maxlinelen=10000).encode()}"')
        attachment.add_header('Content-Disposition', 'attachment', filename=('utf-8', '', document.filename))
        message.attach(attachment)
    return message.as_bytes(policy=compat32.clone(linesep='\r\n'))
