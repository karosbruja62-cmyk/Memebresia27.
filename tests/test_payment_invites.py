import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace

os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("ADMIN_IDS", "999")
os.environ.pop("DATABASE_URL", None)

import main as bot


class FakeBot:
    def __init__(self):
        self.invites = []
        self.revoked = []
        self.messages = []
        self.banned = []
        self.member_status = "left"

    async def create_chat_invite_link(self, chat_id, **kwargs):
        self.invites.append((chat_id, kwargs))
        return SimpleNamespace(
            invite_link=f"https://t.me/+invite{len(self.invites)}",
            name=kwargs["name"],
        )

    async def revoke_chat_invite_link(self, chat_id, invite_link):
        self.revoked.append((chat_id, invite_link))

    async def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status=self.member_status)

    async def send_message(self, chat_id, text):
        self.messages.append((chat_id, text))

    async def ban_chat_member(self, chat_id, user_id):
        self.banned.append((chat_id, user_id))

    async def unban_chat_member(self, chat_id, user_id, only_if_banned):
        return None

    async def edit_message_caption(self, **kwargs):
        return None


class FakeQuery:
    def __init__(self, data):
        self.data = data
        self.from_user = SimpleNamespace(id=999, full_name="Admin")
        self.answers = []

    async def answer(self, *args, **kwargs):
        self.answers.append((args, kwargs))


class FakeMessage:
    def __init__(self):
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)


class PaymentInviteTests(unittest.TestCase):
    chat_id = -100123
    user_id = 12345

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = bot.DB_PATH
        self.old_url = bot.DATABASE_URL
        self.old_admins = bot.ADMIN_IDS
        bot.DB_PATH = os.path.join(self.tmp.name, "test.db")
        bot.DATABASE_URL = None
        bot.ADMIN_IDS = {999}
        bot.init_db()
        bot.init_pagos()
        bot.run(
            "INSERT INTO canales (chat_id, alias, titulo, activo) VALUES (?, ?, ?, 1)",
            (self.chat_id, "prueba", "Canal de prueba"),
        )
        self.fake_bot = FakeBot()
        self.context = SimpleNamespace(bot=self.fake_bot)

    def tearDown(self):
        bot.DB_PATH = self.old_path
        bot.DATABASE_URL = self.old_url
        bot.ADMIN_IDS = self.old_admins
        self.tmp.cleanup()

    def insertar_pago(self, pago_id=1):
        bot.run(
            "INSERT INTO pagos "
            "(id, user_id, username, nombre, file_id, chat_id, fecha, estado) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'pendiente')",
            (pago_id, self.user_id, "usuario", "Usuario", "file-id",
             self.chat_id, bot.iso(bot.ahora())),
        )

    def insertar_acceso_y_enlace(self, pago_id=1, identificador="acceso-1"):
        bot.run(
            "INSERT INTO accesos_pago "
            "(pago_id, user_id, chat_id, segundos, estado, creada) "
            "VALUES (?, ?, ?, ?, 'pendiente', ?)",
            (pago_id, self.user_id, self.chat_id, 30 * 86400, bot.iso(bot.ahora())),
        )
        bot.run(
            "INSERT INTO enlaces_acceso "
            "(identificador, pago_id, user_id, chat_id, invite_link, creada, vence, estado) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'pendiente')",
            (identificador, pago_id, self.user_id, self.chat_id, "https://t.me/+old", bot.iso(bot.ahora()),
             bot.iso(bot.ahora() + bot.timedelta(seconds=600))),
        )

    def test_approving_payment_sends_personal_link_instead_of_key(self):
        self.insertar_pago()
        query = FakeQuery("aprobar_1")
        update = SimpleNamespace(callback_query=query)

        asyncio.run(bot.decidir_pago(update, self.context))

        self.assertEqual(self.fake_bot.invites[0][1]["member_limit"], 1)
        self.assertEqual(
            self.fake_bot.invites[0][1]["name"],
            bot.run("SELECT identificador FROM enlaces_acceso", (), "one")["identificador"],
        )
        self.assertIn("https://t.me/+invite1", self.fake_bot.messages[0][1])
        self.assertNotIn("/canjear", self.fake_bot.messages[0][1])
        self.assertEqual(bot.run("SELECT COUNT(*) AS n FROM llaves", (), "one")["n"], 0)
        self.assertEqual(
            bot.run("SELECT estado FROM accesos_pago WHERE pago_id = 1", (), "one")["estado"],
            "pendiente",
        )

    def test_authorized_join_activates_membership_and_revokes_link(self):
        self.insertar_acceso_y_enlace()
        user = SimpleNamespace(id=self.user_id, full_name="Usuario", is_bot=False)
        update = SimpleNamespace(
            invite_link=SimpleNamespace(name="acceso-1", invite_link="https://t.me/+old")
        )
        update.chat = SimpleNamespace(id=self.chat_id)

        handled = asyncio.run(
            bot.procesar_entrada_acceso(
                self.context, update, {"alias": "prueba", "titulo": "Canal de prueba"}, user
            )
        )

        self.assertTrue(handled)
        self.assertEqual(bot.obtener(self.user_id, self.chat_id)["estado"], "activo")
        self.assertEqual(
            bot.run("SELECT estado FROM accesos_pago WHERE pago_id = 1", (), "one")["estado"],
            "activado",
        )
        self.assertEqual(
            bot.run("SELECT estado FROM enlaces_acceso WHERE identificador = 'acceso-1'", (), "one")["estado"],
            "usado",
        )
        self.assertIn((self.chat_id, "https://t.me/+old"), self.fake_bot.revoked)

    def test_forwarded_link_does_not_grant_access_to_another_user(self):
        self.insertar_acceso_y_enlace()
        user = SimpleNamespace(id=67890, full_name="Intruso", is_bot=False)
        update = SimpleNamespace(
            invite_link=SimpleNamespace(name="acceso-1", invite_link="https://t.me/+old")
        )
        update.chat = SimpleNamespace(id=self.chat_id)

        handled = asyncio.run(
            bot.procesar_entrada_acceso(
                self.context, update, {"alias": "prueba", "titulo": "Canal de prueba"}, user
            )
        )

        self.assertTrue(handled)
        self.assertIsNone(bot.obtener(user.id, self.chat_id))
        self.assertEqual(
            bot.run("SELECT estado FROM accesos_pago WHERE pago_id = 1", (), "one")["estado"],
            "pendiente",
        )
        self.assertEqual(
            bot.run("SELECT estado FROM enlaces_acceso WHERE identificador = 'acceso-1'", (), "one")["estado"],
            "rechazado",
        )
        self.assertEqual(len(self.fake_bot.invites), 1)
        self.assertTrue(any(chat_id == self.user_id for chat_id, _ in self.fake_bot.messages))
        self.assertIn((self.chat_id, user.id), self.fake_bot.banned)

    def test_unrecorded_payment_link_is_not_auto_registered(self):
        user = SimpleNamespace(id=67890, full_name="Intruso", is_bot=False)
        update = SimpleNamespace(
            invite_link=SimpleNamespace(
                name="p-" + "a" * 24,
                invite_link="https://t.me/+untracked",
            ),
            chat=SimpleNamespace(id=self.chat_id),
        )

        handled = asyncio.run(
            bot.procesar_entrada_acceso(
                self.context, update, {"alias": "prueba", "titulo": "Canal de prueba"}, user
            )
        )

        self.assertTrue(handled)
        self.assertIsNone(bot.obtener(user.id, self.chat_id))
        self.assertIn((self.chat_id, user.id), self.fake_bot.banned)

    def test_membership_link_is_bound_to_its_telegram_account(self):
        bot.registrar(self.user_id, self.chat_id, "Usuario", 30, sumar=False)
        url = asyncio.run(
            bot.crear_enlace(self.context, self.chat_id, self.user_id)
        )
        link = bot.run(
            "SELECT * FROM enlaces_acceso WHERE invite_link = ?", (url,), "one"
        )
        intruso = SimpleNamespace(id=67890, full_name="Intruso", is_bot=False)
        update = SimpleNamespace(
            invite_link=SimpleNamespace(name=link["identificador"], invite_link=url),
            chat=SimpleNamespace(id=self.chat_id),
        )

        handled = asyncio.run(
            bot.procesar_entrada_acceso(
                self.context, update, {"alias": "prueba", "titulo": "Canal de prueba"}, intruso
            )
        )

        self.assertTrue(handled)
        self.assertIsNone(bot.obtener(intruso.id, self.chat_id))
        self.assertEqual(len(self.fake_bot.invites), 2)
        self.assertEqual(
            bot.run(
                "SELECT estado FROM enlaces_acceso WHERE identificador = ?",
                (link["identificador"],),
                "one",
            )["estado"],
            "rechazado",
        )

    def test_authorized_membership_link_is_revoked_after_use(self):
        bot.registrar(self.user_id, self.chat_id, "Usuario", 30, sumar=False)
        url = asyncio.run(
            bot.crear_enlace(self.context, self.chat_id, self.user_id)
        )
        link = bot.run(
            "SELECT * FROM enlaces_acceso WHERE invite_link = ?", (url,), "one"
        )
        user = SimpleNamespace(id=self.user_id, full_name="Usuario", is_bot=False)
        update = SimpleNamespace(
            invite_link=SimpleNamespace(name=link["identificador"], invite_link=url),
            chat=SimpleNamespace(id=self.chat_id),
        )

        handled = asyncio.run(
            bot.procesar_entrada_acceso(
                self.context, update, {"alias": "prueba", "titulo": "Canal de prueba"}, user
            )
        )

        self.assertTrue(handled)
        self.assertIn((self.chat_id, url), self.fake_bot.revoked)
        self.assertEqual(
            bot.run(
                "SELECT estado FROM enlaces_acceso WHERE identificador = ?",
                (link["identificador"],),
                "one",
            )["estado"],
            "usado",
        )

    def test_renewal_for_existing_member_happens_on_approval_without_invite(self):
        self.insertar_pago()
        vence_anterior = bot.registrar(
            self.user_id, self.chat_id, "Usuario", 30, sumar=False
        )
        self.fake_bot.member_status = "member"
        query = FakeQuery("aprobar_1")
        update = SimpleNamespace(callback_query=query)

        asyncio.run(bot.decidir_pago(update, self.context))

        self.assertEqual(self.fake_bot.invites, [])
        self.assertIn("tu membresía fue renovada", self.fake_bot.messages[0][1])
        self.assertGreater(
            bot.parse(bot.obtener(self.user_id, self.chat_id)["vence"]),
            bot.parse(vence_anterior),
        )

    def test_pending_access_can_get_a_replacement_link(self):
        self.insertar_acceso_y_enlace()
        message = FakeMessage()
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(type="private"),
            effective_user=SimpleNamespace(id=self.user_id),
            message=message,
        )

        asyncio.run(bot.enlace(update, self.context))

        self.assertEqual(len(self.fake_bot.invites), 1)
        self.assertIn((self.chat_id, "https://t.me/+old"), self.fake_bot.revoked)
        self.assertIn("https://t.me/+invite1", message.replies[0])
        self.assertEqual(
            bot.run(
                "SELECT estado FROM enlaces_acceso WHERE identificador = 'acceso-1'",
                (),
                "one",
            )["estado"],
            "reemplazado",
        )

    def test_expired_invite_url_is_cleared_by_membership_sweep(self):
        self.insertar_acceso_y_enlace()
        bot.run(
            "UPDATE enlaces_acceso SET vence = ? WHERE identificador = 'acceso-1'",
            (bot.iso(bot.ahora() - bot.timedelta(seconds=1)),),
        )

        asyncio.run(bot.revisar(self.context))

        enlace = bot.run(
            "SELECT estado, invite_link FROM enlaces_acceso "
            "WHERE identificador = 'acceso-1'",
            (),
            "one",
        )
        self.assertEqual(enlace["estado"], "expirado")
        self.assertIsNone(enlace["invite_link"])


if __name__ == "__main__":
    unittest.main()
