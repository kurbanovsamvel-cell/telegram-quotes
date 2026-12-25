"""TASK-040 short footer: historical wire compatibility and exact new payload."""
from unittest import TestCase
from unittest.mock import patch
from telegram_bot import (telegram_client as tg, regular_mtproto as mt, scheduler,
    regular_text as rt, schedule_rules as rules, regular_checkpoint as cp, regular_github as gh)
import test_task033_footer as wire_fixtures
from test_task033_footer import multipart_fields
import test_task039_card_medium as medium_fixtures
from test_task039_card_medium import DAY3
from test_task037_mtproto import FakeBackend
from test_regular_text import uid
import json

class ShortFooterWireTests(TestCase):
    setUp=wire_fixtures.WireTests.setUp
    def test_short_text_and_photo_exact_links(self):
        post=dict(self.posts[0],text="😀 Пример",author="Автор")
        c={"schema_version":1,"posts":[post]}
        p=self.client.prepare(c,self.root,post_id=post["id"],cta_planned=True,footer_mode=True,short_footer=True)
        body=json.loads(p.body)
        self.assertEqual(body["text"],"😀 Пример\n– Автор\n\nСсылка на канал | Сайт автора")
        for ent,(label,url) in zip(body["entities"],tg.SHORT_FOOTER_LINKS):
            self.assertEqual(ent["url"],url)
            raw=body["text"].encode("utf-16-le")
            self.assertEqual(raw[2*ent["offset"]:2*(ent["offset"]+ent["length"])].decode("utf-16-le"),label)
        self.assertEqual(body["link_preview_options"],{"is_disabled":True})
        old=self.client.prepare(c,self.root,post_id=post["id"],cta_planned=True,footer_mode=True)
        self.assertTrue(json.loads(old.body)["text"].endswith(tg.FOOTER_TEXT))
        self.assertNotEqual(old.payload_digest,p.payload_digest)
        no=self.client.prepare(c,self.root,post_id=post["id"],cta_planned=False,footer_mode=True,short_footer=True)
        old_no=self.client.prepare(c,self.root,post_id=post["id"],cta_planned=False,footer_mode=True)
        self.assertEqual(no.payload_digest,old_no.payload_digest)
        from test_task032_balanced import card_fixture
        cards,assets=card_fixture(self.posts)
        v=next(v for v in cards if v["post_id"]==self.posts[0]["id"])
        (self.root/"images").mkdir()
        (self.root/v["media"]).write_bytes(assets[v["media"]])
        effective,*_=scheduler._materialize(self.posts[0],v)
        photo=self.client.prepare(effective,self.root,post_id=post["id"],cta_planned=True,footer_mode=True,short_footer=True)
        fields=multipart_fields(photo)
        self.assertEqual(fields["caption"].decode(),tg.SHORT_FOOTER_TEXT)
        self.assertEqual(json.loads(fields["caption_entities"])[1]["url"],"https://gestalt-online.ru/")
        self.assertEqual(json.loads(fields["caption_entities"])[1]["length"],11)
        with self.assertRaises(tg.ClientError):
            self.client.prepare(c,self.root,post_id=post["id"],cta_planned=True,short_footer=True)

class HistoricMediumPlanTests(TestCase):
    setUp=medium_fixtures.MediumTests.setUp
    install_medium=medium_fixtures.MediumTests.install_medium
    def test_frozen_v5_remains_publishable_after_upgrade(self):
        bundle=self.install_medium(DAY3," Исторический пятый профиль.")
        original=rt.footer_profile
        def legacy_profile(carry,**kwargs):
            return original(carry,**{**kwargs,"short_footer":False})
        with patch.object(rt,"footer_profile",side_effect=legacy_profile):
            e=self.store.rotate(bundle,self.root,at=DAY3,run_id=uid()).state["journal"][-1]
        self.assertEqual(e["profile"]["hourly_policy"],rules.MEDIUM_FOOTER_HOURLY_POLICY)
        self.assertEqual(cp.check_bundle(self.store._read().record,bundle,self.root),bundle.catalog(self.root))
        a=next(a for a in e["assignments"] if a["cta_planned"])
        f=FakeBackend(store=self.store,ident=124)
        at=rules.parse_at(a["planned_at"])
        with mt.MTProtoPublisher(backend=f) as client:
            self.assertEqual(gh.day_tick(self.store,bundle,self.root,clock=lambda:at,client=client,run_id=uid()).status,"confirmed")
        self.assertTrue(f.sends[0].text.endswith(tg.FOOTER_TEXT))
        self.assertEqual(f.sends[0].payload_digest,a["payload_digest"])
