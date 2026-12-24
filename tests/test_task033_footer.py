"""TASK-033 offline deterministic footer and pinned Telegram payload tests."""
from collections import Counter
import copy
from datetime import timedelta
from email import policy
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from telegram_bot import (regular_text as rt, regular_media as media,
    regular_github as gh, regular_checkpoint as cp, regular_release as rel,
    scheduler, schedule_rules as rules, telegram_client as tg, content,
    sharded_git_journal as journal, live_regular as live)
from test_regular_github import FakeGitHub, Transport
from test_regular_text import confirmed_pilot, ROOT, uid, rows_bytes, mixed_rows
import test_task032_balanced as balanced

DAY1=balanced.DAY1
LABELS=("Ссылка на канал","Сайт автора канала")
URLS=("https://t.me/psy_support_office","https://gestalt-online.ru/")
FOOTER=" | ".join(LABELS)


def labels_from_entities(text,entities):
    raw=text.encode("utf-16-le")
    return tuple(raw[e["offset"]*2:(e["offset"]+e["length"])*2].decode("utf-16-le") for e in entities)


def multipart_fields(prepared):
    msg=BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: "+prepared.content_type.encode("ascii")+b"\r\nMIME-Version: 1.0\r\n\r\n"+prepared.body)
    return {p.get_param("name",header="Content-Disposition"):p.get_payload(decode=True) for p in msg.iter_parts()}


def assert_links(test,text,entities):
    test.assertEqual(labels_from_entities(text,entities),LABELS)
    test.assertEqual(tuple(e["url"] for e in entities),URLS)
    test.assertEqual([e["type"] for e in entities],["text_link","text_link"])
    test.assertEqual(len(entities),2)


class FooterIntervals(TestCase):
    def test_thousand_random_seeds_multi_day_gap_and_carry_exact(self):
        patterns=set()
        for seed in range(1000):
            carry=0; positions=[]
            for day in range(4):
                profile=rt.footer_profile(carry)
                flags=rules.footer_flags(profile,seed*4+day,60)
                self.assertEqual(flags,rules.footer_flags(profile,seed*4+day,60))
                day_positions=[i for i,yes in enumerate(flags,1) if yes]
                self.assertGreaterEqual(len(day_positions),4)
                self.assertLessEqual(len(day_positions),6)
                positions.extend(60*day+i for i in day_positions)
                carry=rules.footer_tail({"profile":profile,"seed":seed*4+day,
                                         "assignments":[{"cta_planned":f} for f in flags]})
                self.assertEqual(carry,60-day_positions[-1])
                self.assertLess(carry,15)
            self.assertTrue(10<=positions[0]<=15)
            self.assertTrue(all(10<=b-a<=15 for a,b in zip(positions,positions[1:])))
            patterns.add(tuple(positions))
        self.assertGreater(len(patterns),100)
        self.assertEqual(rules.footer_tail({"profile":rt.balanced_profile()}),0)

    def test_profile_version_and_bad_carry_are_fail_closed(self):
        old=rt.balanced_profile()
        self.assertTrue(rules.balanced_policy(old));self.assertFalse(rules.footer_policy(old))
        for carry in (-1,15,True,None):
            with self.assertRaises(rules.ScheduleError):rt.footer_profile(carry)
        with self.assertRaises(rules.ScheduleError):rules.validate_profile(dict(old,footer_carry=0))


class WireTests(TestCase):
    def setUp(self):
        temp=TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        raw=balanced.sample_raw()
        b=rt.ApprovedTextBundle(rules.local_day(DAY1),"a"*40,rt.digest(raw),raw)
        self.posts=b.catalog(self.root)["posts"]
        no_send=type("NoSend",(),{"send":lambda *_:self.fail("network forbidden")})()
        self.client=tg.TelegramClient(token="1:"+"fixture_only_"*3,target=-123,transport=no_send)

    def test_text_entities_utf16_literal_special_chars_and_no_preview(self):
        post=dict(self.posts[0],text="😀 <b>Тест</b> & «цитата»",author="Тестовый Автор")
        catalog={"schema_version":1,"posts":[post]}
        prepared=self.client.prepare(catalog,self.root,post_id=post["id"],cta_planned=True,footer_mode=True)
        body=json.loads(prepared.body)
        self.assertEqual(body["text"],post["text"]+"\n– Тестовый Автор\n\n"+FOOTER)
        assert_links(self,body["text"],body["entities"])
        self.assertEqual(body["link_preview_options"],{"is_disabled":True})
        self.assertNotIn("parse_mode",body)
        self.assertEqual(body["entities"][0]["offset"],content.utf16_units(post["text"]+"\n– Тестовый Автор\n\n"))
        canonical={"method":"sendMessage","text":body["text"],"media_sha256":None,"cta_planned":True,
                   "suffix":None,"entities":body["entities"],"link_preview_options":{"is_disabled":True}}
        self.assertEqual(prepared.payload_digest,hashlib.sha256(json.dumps(canonical,ensure_ascii=False,
            sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest())

    def test_card_footer_only_and_unselected_wire_unchanged(self):
        p=self.posts[0]
        cards,assets=balanced.card_fixture(self.posts)
        variant=next(v for v in cards if v["post_id"]==p["id"])
        (self.root/"images").mkdir();(self.root/variant["media"]).write_bytes(assets[variant["media"]])
        effective,_,_,_=scheduler._materialize(p,variant)
        yes=self.client.prepare(effective,self.root,post_id=p["id"],cta_planned=True,footer_mode=True)
        fields=multipart_fields(yes)
        self.assertEqual(fields["caption"].decode(),FOOTER)
        assert_links(self,fields["caption"].decode(),json.loads(fields["caption_entities"]))
        self.assertNotIn("parse_mode",fields);self.assertNotIn("link_preview_options",fields)
        self.assertNotIn(p["text"].encode(),fields["caption"])
        no=self.client.prepare(effective,self.root,post_id=p["id"],cta_planned=False,footer_mode=True)
        old=self.client.prepare(effective,self.root,post_id=p["id"],cta_planned=False)
        self.assertEqual(no.body,old.body);self.assertEqual(no.payload_digest,old.payload_digest)
        self.assertNotIn("caption",multipart_fields(no));self.assertNotIn("caption_entities",multipart_fields(no))
        # A nonempty card caption may not be combined with the new footer.
        legacy,_,_,_=scheduler._materialize(p,variant,legacy_caption=True)
        with self.assertRaises(tg.ClientError):
            self.client.prepare(legacy,self.root,post_id=p["id"],cta_planned=True,footer_mode=True)

    def test_old_text_cta_bytes_and_nonselected_text_digest_unchanged(self):
        post=dict(self.posts[0],cta_policy="inherit")
        catalog={"schema_version":1,"posts":[post]}
        old=self.client.prepare(catalog,self.root,post_id=post["id"],cta_planned=True)
        expected=content.render_text(post)+"\n\n"+tg.CTA_TEXT
        self.assertEqual(json.loads(old.body),{"chat_id":-123,"text":expected})
        raw=json.dumps({"method":"sendMessage","text":expected,"media_sha256":None,
                        "cta_planned":True,"suffix":None},ensure_ascii=False,sort_keys=True,
                       separators=(",",":"),allow_nan=False).encode()
        self.assertEqual(old.payload_digest,hashlib.sha256(raw).hexdigest())
        no=self.client.prepare(catalog,self.root,post_id=post["id"],cta_planned=False,footer_mode=True)
        previous=self.client.prepare(catalog,self.root,post_id=post["id"],cta_planned=False)
        self.assertEqual(no.body,previous.body);self.assertEqual(no.payload_digest,previous.payload_digest)

    def test_oversized_or_duplicate_footer_and_video_fail_closed(self):
        for text in ("а"*content.TEXT_LIMIT, "Повтор "+FOOTER):
            post=dict(self.posts[0],text=text,author=None)
            with self.assertRaises(tg.ClientError):
                self.client.prepare({"schema_version":1,"posts":[post]},self.root,post_id=post["id"],
                                    cta_planned=True,footer_mode=True)
        with self.assertRaises(tg.ClientError):tg._footer_payload("video","")


class FooterRolloverTests(TestCase):
    def setUp(self):
        for target in ("socket.socket","socket.create_connection","http.client.HTTPSConnection"):
            x=patch(target,side_effect=AssertionError("network forbidden"));x.start();self.addCleanup(x.stop)
        t=TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        pilot,witness=confirmed_pilot();record=cp.commission(pilot,witness)
        self.fake=FakeGitHub()
        sh=self.fake.put(gh.STATE,{**pilot,cp.CHECKPOINT:cp.encode(record)})
        self.fake.put(gh.WITNESS,{gh.ANCHOR:journal._encode({"phase":"ready","commit":sh,"digest":cp.chain(cp.encode(record)),"revision":4})})
        self.assets={}
        def reader(commit,path):return self.assets[commit][path]
        self.files=gh.GitHubFiles(self.fake.execute,media_reader=reader)
        self.store=gh.RegularStore(self.files)
        self.transport=Transport(self.store)
        self.requests=[]
        def send(req):
            method=req.url.rsplit("/",1)[1]
            self.requests.append(req)
            self.assertIn(method,("sendPhoto","sendMessage"))
            return self.transport.send(req)
        self.client=tg.TelegramClient(token="1:"+"fixture_only_"*3,target=-123,
                    transport=live.ApprovedTransport(type("T",(),{"send":lambda _,r:send(r)})()))

    def install(self,at,suffix):
        rows=mixed_rows((ROOT/"content/trial/quotes.csv").read_bytes())
        raw=rows_bytes([(text+suffix,author) for text,author in rows])
        day=rules.local_day(at)
        base=rt.ApprovedTextBundle(day,"a"*40,rt.digest(raw),raw)
        heavy=day>=rules.HEAVY_START_DAY
        cards,assets=balanced.card_fixture(base.catalog(self.root)["posts"],per=24 if heavy else 15)
        data=journal._encode(cards)
        kind=media.ApprovedCardHeavyBundle if heavy else media.ApprovedCardBundle
        bundle=kind(day,"a"*40,rt.digest(raw),raw,rt.digest(data),data)
        approval=gh.make_approval(bundle,self.root,owner_approved=True)
        oid=self.fake.put(gh.CONTENT,{gh.CSV:raw,gh.APPROVAL:approval,media.VARIANTS:data})
        self.assets[oid]=assets
        return rel.daily_ready(self.files,day,self.root,balanced_required=True)

    def test_real_rollover_and_service_wire_footer_for_both_formats_across_days(self):
        b=self.install(DAY1," Тестовый день A.")
        posts={p["id"]:p for p in b.catalog(self.root)["posts"]}
        plan=self.store.rotate(b,self.root,at=DAY1,run_id=uid()).state
        event=plan["journal"][-1]
        assignments=event["assignments"]
        self.assertEqual(event["profile"],rt.footer_profile(0))
        self.assertEqual(Counter(a["variant_type"] for a in assignments),{"card":30,"plain":30})
        flags=[a["cta_planned"] for a in assignments]
        self.assertEqual(flags,rules.footer_flags(event["profile"],event["seed"],60))
        pick=sorted([next(a for a in assignments if a["variant_type"]==kind and a["cta_planned"]==footer)
                     for kind in ("card","plain") for footer in (True,False)],key=lambda a:a["planned_at"])
        for a in pick:
            with TemporaryDirectory() as d:
                now=rules.parse_at(a["planned_at"])
                pinned=self.store.pinned_bundle(Path(d))
                self.assertEqual(pinned,b)
                result=gh.day_tick(self.store,pinned,Path(d),clock=lambda:now,client=self.client,run_id=uid())
                self.assertEqual(result.status,"confirmed")
        self.assertEqual(len(self.requests),4)
        for a,req in zip(pick,self.requests):
            if a["variant_type"]=="plain":
                p=posts[a["post_id"]]
                body=json.loads(req.body)
                expected=p["text"]+("\n– "+p["author"] if p["author"] else "")
                if a["cta_planned"]:
                    self.assertEqual(body["text"],expected+"\n\n"+FOOTER)
                    assert_links(self,body["text"],body["entities"])
                    self.assertEqual(body["link_preview_options"],{"is_disabled":True})
                else:
                    self.assertEqual(body["text"],expected);self.assertNotIn("entities",body)
            else:
                fields=multipart_fields(req)
                if a["cta_planned"]:
                    self.assertEqual(fields["caption"].decode(),FOOTER)
                    assert_links(self,FOOTER,json.loads(fields["caption_entities"]))
                else:
                    self.assertNotIn("caption",fields);self.assertNotIn("caption_entities",fields)
        before=self.store._read().record
        self.assertEqual(before["last_message_id"],127)
        self.assertEqual(before["events"][0]["assignments"],assignments)
        # Rollover retains stable position in the planned stream even if
        # actual expired/unsent posts mean delivered spacing is different.
        at=DAY1+timedelta(days=1)
        b2=self.install(at," Тестовый день B.")
        with TemporaryDirectory() as d:
            p2=self.store.rotate(b2,Path(d),at=at,run_id=uid()).state["journal"][-1]
        self.assertEqual(p2["profile"]["footer_carry"],rules.footer_tail(event))
        self.assertEqual(p2["profile"],rt.footer_profile(rules.footer_tail(event),card_heavy=True))
        self.assertEqual(Counter(a["variant_type"] for a in p2["assignments"]),{"card":48,"plain":12})
        positions=[i for i,a in enumerate(assignments+p2["assignments"],1) if a["cta_planned"]]
        self.assertTrue(all(10<=y-x<=15 for x,y in zip(positions,positions[1:])))
        self.assertFalse({a["post_id"] for a in assignments}&{a["post_id"] for a in p2["assignments"]})
        self.assertEqual(self.store._read().record["last_message_id"],127)

    def test_tampered_footer_flags_fail_state_replay(self):
        b=self.install(DAY1," Тестовый день C.")
        self.store.rotate(b,self.root,at=DAY1,run_id=uid())
        record=copy.deepcopy(self.store._read().record)
        record["events"][0]["assignments"][0]["cta_planned"]=not record["events"][0]["assignments"][0]["cta_planned"]
        with self.assertRaises(Exception):cp.projection(record)
        self.assertEqual(self.requests,[])
