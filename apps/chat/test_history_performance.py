from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.common.crypto import encrypt_text

from .models import Conversation, Message

User = get_user_model()


class MessageHistoryTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="ana", email="ana@test.dev", password="senha-forte-123"
        )
        self.other = User.objects.create_user(
            username="bia", email="bia@test.dev", password="senha-forte-123"
        )
        self.conversation = Conversation.objects.create(created_by=self.user)
        self.conversation.participants.add(self.user, self.other)
        ciphertext = encrypt_text("oi")
        Message.objects.bulk_create(
            [
                Message(
                    conversation=self.conversation,
                    sender=self.user if i % 2 else self.other,
                    ciphertext=ciphertext,
                )
                for i in range(45)
            ]
        )
        self.client.force_authenticate(self.user)
        self.url = f"/api/v1/chat/conversations/{self.conversation.pk}/messages/"

    def test_default_page_is_30_most_recent_in_order(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 30)
        self.assertEqual(response["X-Has-More"], "1")
        ids = [item["id"] for item in response.data]
        self.assertEqual(ids, sorted(ids))

    def test_before_paginates_older_messages(self):
        first = self.client.get(self.url)
        oldest = first.data[0]["id"]
        older = self.client.get(f"{self.url}?before={oldest}")
        self.assertEqual(len(older.data), 15)
        self.assertEqual(older["X-Has-More"], "0")
        self.assertTrue(all(item["id"] < oldest for item in older.data))

    def test_history_payload_is_lean(self):
        response = self.client.get(self.url)
        item = response.data[0]
        self.assertEqual(set(item), {"id", "sender", "content", "created_at", "read_at"})
        self.assertEqual(set(item["sender"]), {"id", "username", "display_name"})
        self.assertEqual(item["content"], "oi")
