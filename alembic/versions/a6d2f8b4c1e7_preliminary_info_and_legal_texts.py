"""The "Ön Bilgilendirme Formu" on an order, and the legal texts brought up to date

orders.preliminary_info_accepted_at: when the buyer confirmed the pre-contract
form (Mesafeli Sözleşmeler Yönetmeliği md. 5–7). Nullable; past orders stay null.

legal_documents: four texts were rewritten in app/core/legal_texts.py — the
seller's official details, the distance sales agreement the site publishes, and
a cookie policy that names Google Analytics 4 and Microsoft Clarity (the old one
said the site used no analytics cookies). A row that still holds the text the
shop was set up with is removed, so the new one shows; a missing row has always
read as the text in the code. A text edited in the panel is not that text, and
is left alone. The old text is recognised by its digest.

Downgrade drops the column. The removed rows need no restoring: the code of that
revision shows its own text for a missing row.

Revision ID: a6d2f8b4c1e7
Revises: e3a7c1d9b5f2
Create Date: 2026-12-29
"""

import hashlib
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a6d2f8b4c1e7"
down_revision: Union[str, None] = "e3a7c1d9b5f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# SHA-256 of "title\nbody" as each was set up (the editor's HTML).
SET_UP_WITH = {
    "PRIVACY": "6f513eed552bf69849c0453513410e316b6bb3a3f950d566afa979f14debf6ff",
    "DISTANCE_SALES": "6927337b15d9d32ae4104a641bbc9c6f3ce5b001f340535533b947f48e28e4bc",
    "TERMS": "c31dac9d1a417614fc3a02cd277bdbda59dd8a0ba546bba1a89208a8d720bf60",
    "COOKIES": "bd3f893302114ec45d54fa4ea3d234d540896350c031a95f7a675fd4e1b65b60",
}


def upgrade() -> None:
    op.add_column("orders", sa.Column("preliminary_info_accepted_at", sa.DateTime(timezone=True), nullable=True))

    conn = op.get_bind()
    for key, title, body in conn.execute(sa.text("SELECT key, title, body FROM legal_documents")).all():
        if hashlib.sha256(f"{title}\n{body}".encode()).hexdigest() == SET_UP_WITH.get(key):
            conn.execute(sa.text("DELETE FROM legal_documents WHERE key = :key"), {"key": key})


def downgrade() -> None:
    op.drop_column("orders", "preliminary_info_accepted_at")
