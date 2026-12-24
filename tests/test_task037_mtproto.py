"""TASK-037: no Telegram network, no real token, no new state schema."""
import asyncio
from datetime import timedelta
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as S
from unittest import TestCase
from unittest.mock import patch

from telegram_bot import (regular_mtproto as mt, telegram_client as tg,
    regular_text as rt, regular_media as media, regular_github as gh,
    regular_checkpoint as cp, regular_release as rel, schedule_rules as rules,
    scheduler, sharded_git_journal as journal, live_regular as live)
from test_regular_github import FakeGitHub
from test_regular_text import confirmed_pilot, uid
from test_task032_balanced import DAY1, sample_raw, card_fixture
from test_task033_footer import FOOTER, assert_links

DAY2=DAY1+timedelta(days=1)
FAKE_TOKEN="1:"+("fixture_only_"*3)
FAKE_HASH="0"*32
FAKE_CHANNEL=1234

def receipt(p, *, ident=124, override=None):
    value=dict(id=ident,peer_id=S(channel_id=FAKE_CHANNEL),from_id=None,post=True,
               post_author=None,message=p.text,photo=object() if p.kind=="photo" else None,
               entities=[S(offset=e["offset"],length=e["length"],url=e["url"]) for e in p.entities])
    value.update(override or {})
    return S(**value)

class FakeBackend:
    def __init__(self, *, store=None, ident=124, override=None, failure=None, open_error=False):
        self.open_calls=self.close_calls=0
        self.sends=[]
        self.store,self.ident,self.override,self.failure,self.open_error=store,ident,override,failure,open_error
    async def open(self):
        self.open_calls+=1
        if self.open_error: raise RuntimeError("no")
        return FAKE_CHANNEL
    async def close(self): self.close_calls+=1
    async def publish(self,p):
        if self.store:
            reserved=[s for s in self.store.read().state["plan_slots"] if s["status"]=="reserved"]
            assert len(reserved)==1 and reserved[0]["assignment"]["payload_digest"]==p.payload_digest
        self.sends.append(p)
        if self.failure: raise self.failure
        return receipt(p,ident=self.ident,override=self.override)

class IdentityTests(TestCase):
    def setUp(self):
        self.me=S(id=1,bot=True,username=None,usernames=[])
        self.identity={"id":1,"is_bot":True,"username":mt.BOT_USERNAME}
        self.chat={"id":-1000000001234,"type":"channel","username":mt.CHANNEL}
        self.channel=S(id=FAKE_CHANNEL,broadcast=True,megagroup=False,min=False,
                       signatures=True,signature_profiles=True,username=mt.CHANNEL,
                       usernames=[],access_hash=1,admin_rights=S(post_messages=True))
    def test_mode_explicit_default_and_no_fallback(self):
        self.assertEqual(mt.transport_mode({}),"bot-api")
        self.assertEqual(mt.transport_mode({"REG_TRANSPORT":"bot-api"}),"bot-api")
        self.assertEqual(mt.transport_mode({"REG_TRANSPORT":"mtproto"}),"mtproto")
        for value in ("MTProto","auto","bad"):
            with self.assertRaises(tg.ClientError): mt.transport_mode({"REG_TRANSPORT":value})
    def test_optional_legacy_username(self):
        mt.verify_identity(self.me,self.identity,FAKE_TOKEN)
        self.me.usernames=[S(active=True,username=mt.BOT_USERNAME)]
        mt.verify_identity(self.me,self.identity,FAKE_TOKEN)
    def test_identity_fail_closed(self):
        for changed in ({"id":2},{"is_bot":False},{"username":"other_bot"},{"username":None}):
            with self.assertRaises(tg.ClientError): mt.verify_identity(self.me,{**self.identity,**changed},FAKE_TOKEN)
        self.me.username="other_bot"
        with self.assertRaises(tg.ClientError): mt.verify_identity(self.me,self.identity,FAKE_TOKEN)
    def test_botapi_exact_target(self):
        self.assertEqual(mt.verify_botapi_chat(self.chat,-1000000001234),-1000000001234)
        self.assertEqual(mt.verify_botapi_chat(self.chat,"@psy_support_office"),-1000000001234)
        for t in (-1000000001235,"@different_channel"):
            with self.assertRaises(tg.ClientError): mt.verify_botapi_chat(self.chat,t)
        with self.assertRaises(tg.ClientError): mt.verify_botapi_chat(dict(self.chat,type="supergroup"),self.chat["id"])
    def test_channel_flags_and_permission(self):
        mt.verify_channel(self.channel,FAKE_CHANNEL)
        for key,bad in (("broadcast",False),("megagroup",True),("min",True),("signatures",False),
                        ("signature_profiles",False),("username","other"),("access_hash",None),("admin_rights",S(post_messages=False))):
            with self.subTest(key=key),self.assertRaises(tg.ClientError):
                mt.verify_channel(S(**dict(vars(self.channel),**{key:bad})),FAKE_CHANNEL)
        with self.assertRaises(tg.ClientError): mt.verify_channel(self.channel,FAKE_CHANNEL+1)
    def test_real_backend_configuration_has_no_network_and_requires_live_release(self):
        with patch("http.client.HTTPSConnection",side_effect=AssertionError("network forbidden")):
            with self.assertRaises(tg.ClientError):
                mt.TelethonBackend(token=FAKE_TOKEN,target="@psy_support_office",api_id="1",api_hash=FAKE_HASH)
            with self.assertRaises(tg.ClientError):
                mt.TelethonBackend(token=FAKE_TOKEN,target="@psy_support_office",api_id="",api_hash=FAKE_HASH,live_release=True)
            b=mt.TelethonBackend(token=FAKE_TOKEN,target="@psy_support_office",api_id="1",api_hash=FAKE_HASH,live_release=True)
            self.assertNotIn(FAKE_TOKEN,repr(b))

class PublisherTests(TestCase):
    def setUp(self):
        for target in ("socket.create_connection","http.client.HTTPSConnection"):
            x=patch(target,side_effect=AssertionError("network forbidden"));x.start();self.addCleanup(x.stop)
        t=TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        raw=sample_raw()
        base=rt.ApprovedTextBundle(rules.local_day(DAY2),"a"*40,rt.digest(raw),raw)
        self.catalog=base.catalog(self.root)
        self.posts=self.catalog["posts"]
        self.cards,self.assets=card_fixture(self.posts,per=24)
        self.root.joinpath("images").mkdir()
        for path,data in self.assets.items(): (self.root/path).write_bytes(data)
        self.no_send=type("NoSend",(),{"send":lambda *_:self.fail("network forbidden")})()
        self.legacy=tg.TelegramClient(token=FAKE_TOKEN,target=-123,transport=self.no_send)
    def card(self):
        p=self.posts[0]
        v=next(v for v in self.cards if v["post_id"]==p["id"])
        return scheduler._materialize(p,v)[0],p["id"]
    def test_digest_matches_old_transport_for_all_card_and_text_footer_cases(self):
        client=mt.MTProtoPublisher(backend=FakeBackend())
        effective,pid=self.card()
        for c,ident in ((self.catalog,self.posts[0]["id"]),(effective,pid)):
            for flag in (False,True):
                for footer in (False,True):
                    p=client.prepare(c,self.root,post_id=ident,cta_planned=flag,footer_mode=footer)
                    old=self.legacy.prepare(c,self.root,post_id=ident,cta_planned=flag,footer_mode=footer)
                    for key in ("post_id","digest","media_sha256","payload_digest","cta_planned","method"):
                        self.assertEqual(getattr(p,key),getattr(old,key))
                    if c is effective and footer:
                        self.assertEqual(p.publication.text,FOOTER if flag else "")
                        self.assertEqual(len(p.publication.entities),2 if flag else 0)
    def test_plain_footer_unicode_and_literal(self):
        p=dict(self.posts[0],text="😀 <b>Тест</b> & цитата",author="Тестовый Автор")
        c={"schema_version":1,"posts":[p]}
        pre=mt.MTProtoPublisher(backend=FakeBackend()).prepare(c,self.root,post_id=p["id"],cta_planned=True,footer_mode=True).publication
        self.assertEqual(pre.text,p["text"]+"\n– Тестовый Автор\n\n"+FOOTER)
        self.assertTrue(pre.disable_preview);assert_links(self,pre.text,pre.entities)
    def test_single_attempt_and_exact_channel_confirmation(self):
        b=FakeBackend()
        with mt.MTProtoPublisher(backend=b) as client:
            p=client.prepare(self.catalog,self.root,post_id=self.posts[0]["id"],cta_planned=False)
            self.assertEqual(client.send(p),tg.Outcome("confirmed",message_id=124))
            with self.assertRaises(tg.ClientError):client.send(p)
        self.assertEqual((b.open_calls,len(b.sends),b.close_calls),(1,1,1))
    def test_sender_receipt_errors_are_unknown(self):
        mutations=[{"from_id":S(user_id=1)},{"from_id":S(channel_id=999)},
                   {"post_author":"bot"},{"peer_id":S(channel_id=999)},{"post":False},{"id":0},
                   {"message":"altered"},{"entities":[]}]
        for kw in mutations:
            b=FakeBackend(override=kw)
            with mt.MTProtoPublisher(backend=b) as client:
                p=client.prepare(self.catalog,self.root,post_id=self.posts[0]["id"],cta_planned=True,footer_mode=True)
                self.assertEqual(client.send(p),tg.Outcome("unknown","ambiguous_response"))
            self.assertEqual(len(b.sends),1)
    def test_channel_sender_explicit_is_confirmed(self):
        b=FakeBackend(override={"from_id":S(channel_id=FAKE_CHANNEL)})
        with mt.MTProtoPublisher(backend=b) as client:
            p=client.prepare(self.catalog,self.root,post_id=self.posts[0]["id"],cta_planned=False)
            self.assertEqual(client.send(p).status,"confirmed")
    def test_photo_requires_photo_and_exact_footer(self):
        c,pid=self.card()
        for override in (None,{"photo":None},{"message":"Дублированная цитата"}):
            with mt.MTProtoPublisher(backend=FakeBackend(override=override)) as client:
                p=client.prepare(c,self.root,post_id=pid,cta_planned=True,footer_mode=True)
                self.assertEqual(client.send(p).status,"confirmed" if override is None else "unknown")
    def test_timeout_and_connection_failure_never_retry(self):
        for err,reason in ((TimeoutError(),"timeout"),(ConnectionError(),"connection_lost"),(RuntimeError(),"ambiguous_response")):
            b=FakeBackend(failure=err)
            with mt.MTProtoPublisher(backend=b) as client:
                p=client.prepare(self.catalog,self.root,post_id=self.posts[0]["id"],cta_planned=False)
                self.assertEqual(client.send(p),tg.Outcome("unknown",reason))
                with self.assertRaises(tg.ClientError):client.send(p)
            self.assertEqual(len(b.sends),1)
    def test_wrong_binding_and_preflight_failure(self):
        a,b=mt.MTProtoPublisher(backend=FakeBackend()),FakeBackend()
        p=a.prepare(self.catalog,self.root,post_id=self.posts[0]["id"],cta_planned=False)
        with mt.MTProtoPublisher(backend=b) as other:
            with self.assertRaises(tg.ClientError):other.send(p)
        self.assertEqual(len(b.sends),0)
        failed=FakeBackend(open_error=True)
        with self.assertRaises(tg.ClientError):
            with mt.MTProtoPublisher(backend=failed):self.fail("unexpected open")
        self.assertEqual((failed.open_calls,failed.close_calls,len(failed.sends)),(1,1,0))

class StateCompatibilityTests(TestCase):
    def setUp(self):
        for target in ("socket.create_connection","http.client.HTTPSConnection"):
            x=patch(target,side_effect=AssertionError("network forbidden"));x.start();self.addCleanup(x.stop)
        t=TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        self.fake=FakeGitHub()
        pilot,witness=confirmed_pilot();record=cp.commission(pilot,witness)
        sh=self.fake.put(gh.STATE,{**pilot,cp.CHECKPOINT:cp.encode(record)})
        self.fake.put(gh.WITNESS,{gh.ANCHOR:journal._encode({"phase":"ready","commit":sh,"digest":cp.chain(cp.encode(record)),"revision":4})})
        self.assets={}
        self.files=gh.GitHubFiles(self.fake.execute,media_reader=lambda _,p:self.assets[p])
        self.store=gh.RegularStore(self.files)
    def install(self,at):
        raw=sample_raw()
        day=rules.local_day(at)
        base=rt.ApprovedTextBundle(day,"a"*40,rt.digest(raw),raw)
        cards,self.assets=card_fixture(base.catalog(self.root)["posts"],per=24 if day>=rules.HEAVY_START_DAY else 15)
        data=journal._encode(cards)
        cls=media.ApprovedCardHeavyBundle if day>=rules.HEAVY_START_DAY else media.ApprovedCardBundle
        b=cls(day,"a"*40,base.sha256,raw,rt.digest(data),data)
        approval=gh.make_approval(b,self.root,owner_approved=True)
        self.fake.put(gh.CONTENT,{gh.CSV:b.raw,gh.APPROVAL:approval,media.VARIANTS:b.variants_raw})
        b=rel.daily_ready(self.files,b.day,self.root,balanced_required=True)
        plan=self.store.rotate(b,self.root,at=at,run_id=uid()).state["journal"][-1]
        return b,plan
    def _both(self,at):
        b,plan=self.install(at)
        cards=[x for x in plan["assignments"] if x["variant_type"]=="card"]
        self.assertEqual(len(cards),48 if rules.local_day(at)>=rules.HEAVY_START_DAY else 30)
        selected=sorted([next((x for x in cards if x["cta_planned"]),cards[0]),
                         next(x for x in plan["assignments"] if x["variant_type"]=="plain")],key=lambda x:x["planned_at"])
        for n,x in enumerate(selected,124):
            f=FakeBackend(store=self.store,ident=n)
            at=rules.parse_at(x["planned_at"])
            with mt.MTProtoPublisher(backend=f) as client:
                out=gh.day_tick(self.store,b,self.root,clock=lambda:at,client=client,run_id=uid())
            self.assertEqual(out.status,"confirmed")
            self.assertEqual(f.sends[0].payload_digest,x["payload_digest"])
        record=self.store._read().record
        self.assertEqual(record["last_message_id"],125)
        self.assertEqual(next(e for e in record["events"] if e["action"]=="schedule_day")["assignments"],plan["assignments"])
    def test_frozen_30_30_plan_survives_transport_change(self):self._both(DAY1)
    def test_frozen_48_12_plan_survives_transport_change(self):self._both(DAY2)
    def test_unknown_stops_following_slots_without_retry_or_replanning(self):
        b,plan=self.install(DAY2)
        selected=plan["assignments"]
        at=rules.parse_at(selected[0]["planned_at"])
        f=FakeBackend(store=self.store,failure=TimeoutError())
        with mt.MTProtoPublisher(backend=f) as client:
            self.assertEqual(gh.day_tick(self.store,b,self.root,clock=lambda:at,client=client,run_id=uid()).status,"unknown")
        last=self.store._read().record
        self.assertEqual(last["events"][-1]["action"],"unknown")
        f2=FakeBackend(store=self.store)
        at=rules.parse_at(selected[1]["planned_at"])
        with mt.MTProtoPublisher(backend=f2) as client:
            self.assertEqual(gh.day_tick(self.store,b,self.root,clock=lambda:at,client=client,run_id=uid()).status,"blocked")
        self.assertEqual(len(f.sends),1);self.assertEqual(len(f2.sends),0)
        self.assertEqual(self.store._read().record,last)
    def test_preflight_failure_leaves_checkpoint_unchanged(self):
        b,_=self.install(DAY2);last=self.store._read().record
        with self.assertRaises(tg.ClientError):
            with mt.MTProtoPublisher(backend=FakeBackend(open_error=True)): self.fail("unexpected")
        self.assertEqual(last,self.store._read().record)

class TelethonWireTests(TestCase):
    def setUp(self):
        if importlib.util.find_spec("telethon") is None:self.skipTest("optional pinned Telethon not installed")
        from telethon import types
        self.types=types
        self.backend=mt.TelethonBackend(token=FAKE_TOKEN,target="@psy_support_office",api_id="1",api_hash=FAKE_HASH,live_release=True)
        self.backend._peer=types.InputPeerChannel(FAKE_CHANNEL,1)
    def test_actual_library_text_arguments_and_utf16_links(self):
        p=tg.Publication("sendMessage","text","😀 "+FOOTER,None,None,"fixture","digest",None,"pd",True,
            tg._footer_payload("text","😀")[1],True)
        calls=[]
        async def send(peer,text,**kw):calls.append((peer,text,kw));return receipt(p)
        self.backend._client=S(send_message=send)
        self.assertEqual(asyncio.run(self.backend.publish(p)).id,124)
        peer,text,kw=calls[0]
        self.assertEqual(peer,self.backend._peer);self.assertEqual(kw["send_as"],peer)
        self.assertIsNone(kw["parse_mode"]);self.assertFalse(kw["link_preview"])
        self.assertEqual([x.url for x in kw["formatting_entities"]],[url for _,url in tg.FOOTER_LINKS])
        self.assertEqual([x.offset for x in kw["formatting_entities"]],[e["offset"] for e in p.entities])
    def test_actual_library_photo_arguments_after_exact_upload(self):
        p=tg.Publication("sendPhoto","photo",FOOTER,".png",b"fixture-png","fixture","digest","media","pd",True,
            tg._footer_payload("photo","")[1],False)
        calls=[]
        file=self.types.InputFile(id=1,parts=1,name="media.png",md5_checksum="0"*32)
        async def upload(f,**kw):calls.append(("upload",f.read(),kw));return file
        async def send(peer,media,**kw):calls.append(("send",peer,media,kw));return receipt(p)
        self.backend._client=S(upload_file=upload,send_file=send)
        self.assertEqual(asyncio.run(self.backend.publish(p)).id,124)
        self.assertEqual(calls[0],("upload",p.data,{"file_name":"media.png"}))
        self.assertIs(calls[1][2],file);kw=calls[1][3]
        self.assertEqual(kw["send_as"],self.backend._peer)
        self.assertEqual(kw["caption"],FOOTER);self.assertFalse(kw["force_document"]);self.assertIsNone(kw["parse_mode"])
        self.assertEqual([e.url for e in kw["formatting_entities"]],[url for _,url in tg.FOOTER_LINKS])
        with self.assertRaises(tg.ClientError):asyncio.run(self.backend.publish(p))
    def test_workflow_same_publisher_and_optional_dependencies(self):
        s=(Path(__file__).resolve().parents[1]/".github/workflows/post-regular.yml").read_text()
        self.assertEqual(s.count("secrets.BOT_TOKEN"),1)
        self.assertIn("group: post-quote",s)
        self.assertIn("if: vars.TELEGRAM_REGULAR_TRANSPORT == 'mtproto'",s)
        self.assertIn("--require-hashes -r requirements-mtproto.txt",s)
        self.assertNotIn("pull_request:",s);self.assertNotIn("push:",s)
