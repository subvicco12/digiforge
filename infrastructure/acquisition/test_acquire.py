"""Offline acquisition collector regressions. No public or Docker calls."""
import base64
import hashlib
import io
import json
import pathlib
import tempfile
import unittest
from contextlib import redirect_stdout
from http.client import IncompleteRead
from unittest.mock import patch

import acquire

class Memory:
    def __init__(self,data):
        self.data=data
    def open(self,*_,**__):
        return io.BytesIO(self.data)

class AcquisitionTests(unittest.TestCase):
    def test_rejected_bytes_are_consumed(self):
        item={"name":"fixture","url":"https://wordpress.org/a","sha256":None}
        with tempfile.TemporaryDirectory() as temp:
            path=pathlib.Path(temp)/"asset"
            budget=acquire.Budget(3)
            with self.assertRaises(ValueError):
                acquire.stage_asset(item,path,budget,opener=Memory(b"four plus more"))
            self.assertEqual((budget.consumed,budget.remaining),(4,-1))
            self.assertEqual(path.stat().st_size,0)

    def test_partial_failed_read_counts_for_svn_budget(self):
        class Failed(io.BytesIO):
            def read(self,_):
                raise IncompleteRead(b"partial")
        class Opener:
            def open(self,*_,**__):
                return Failed()
        with tempfile.TemporaryDirectory() as temp:
            root=pathlib.Path(temp)
            plan=json.loads(pathlib.Path("plan.json").read_bytes())
            budget=acquire.Budget(8192)
            with patch.object(acquire.urllib.request,"build_opener",return_value=Opener()):
                with self.assertRaises(ValueError):
                    acquire.stage_svn(plan,root,budget)
            self.assertEqual(budget.consumed,7)

    def test_rejected_hash_bytes_count_and_origin_retained(self):
        item={"name":"fixture","url":"https://wordpress.org/a","sha256":"a"*64}
        with tempfile.TemporaryDirectory() as temp:
            root=pathlib.Path(temp)
            budget=acquire.Budget(8)
            with self.assertRaises(ValueError):
                acquire.stage_asset(item,root/"bad",budget,opener=Memory(b"test"))
            self.assertEqual(budget.remaining,4)
            record=acquire.stage_asset(item|{"sha256":None},root/"ok",budget,opener=Memory(b"test"))
            self.assertEqual(record["origins"],[item["url"]])
            self.assertEqual(record["status"],"OBSERVED_ONLY")

    def test_missing_parent_and_tampered_identity_denied(self):
        sha="a"*64
        base={"installed_status_sha256":sha}
        suites=["noble","noble-updates","noble-security"]
        releases=[{"id":s,"suite":s,"sha256":sha,"signature_verified":True} for s in suites]
        indexes=[{"id":s+"/"+c,"release":s,"suite":s,"release_sha256":sha,
                  "architecture":"amd64","sha256":sha} for s in suites for c in ("main","universe")]
        pkg={"package":"sample","sha256":sha,"architecture":"amd64","archive_path":"pool/sample.deb",
             "bytes":1,"parents":[{"index":"noble/main","sha256":sha}]}
        graph={"complete":True,"base":base,"keyring_sha256":sha,"requested_roots":["sample"],
               "releases":releases,"indexes":indexes,"packages":[pkg],"selected_count":1}
        acquire.validate_apt_graph(graph,base)
        for parents in ([],[{"index":"foreign","sha256":sha}],[{"index":"noble/main","sha256":"b"*64}]):
            with self.subTest(parents=parents), self.assertRaises(ValueError):
                acquire.validate_apt_graph(graph|{"packages":[pkg|{"parents":parents}]},base)
        for changed in ({"complete":False},{"selected_count":2},{"base":{"installed_status_sha256":"b"*64}}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                acquire.validate_apt_graph(graph|changed,base)

    def test_partial_registry_transfer_cleans_staging(self):
        plan=json.loads(pathlib.Path("plan.json").read_bytes())
        for stop in (1,2,3,4):
            calls=[]
            token=b'{"token":"fixture"}'
            layer={"digest":"sha256:"+"b"*64,"size":1}
            config={"digest":"sha256:"+"c"*64,"size":1}
            manifest=json.dumps({"layers":[layer],"config":config}).encode()
            plan["ubuntu_platform_digest"]="sha256:"+hashlib.sha256(manifest).hexdigest()
            def interrupted(_opener,_request,path,budget,_maximum):
                calls.append(path.name)
                path.write_bytes(b"partial")
                if len(calls)==stop:
                    budget.charge(7)
                    raise OSError("partial")
                if path.name=="config":
                    # On the layer-stage case, present a valid pinned config.
                    data=b'{"os":"linux","architecture":"amd64"}'
                    config["digest"]="sha256:"+hashlib.sha256(data).hexdigest()
                    return len(data),hashlib.sha256(data).hexdigest()
                data=token if path.name=="anonymous-token" else manifest
                path.write_bytes(data)
                return len(data),hashlib.sha256(data).hexdigest()
            if stop==4:
                data=b'{"os":"linux","architecture":"amd64"}'
                config.update(digest="sha256:"+hashlib.sha256(data).hexdigest(),size=len(data))
                manifest=json.dumps({"layers":[layer],"config":config}).encode()
                plan["ubuntu_platform_digest"]="sha256:"+hashlib.sha256(manifest).hexdigest()
                original=interrupted
                def interrupted(*args):
                    if args[2].name=="config":
                        calls.append("config")
                        args[2].write_bytes(data)
                        return len(data),hashlib.sha256(data).hexdigest()
                    return original(*args)
            with self.subTest(stop=stop), tempfile.TemporaryDirectory() as temp:
                root=pathlib.Path(temp)
                with patch.object(acquire,"stream_asset",side_effect=interrupted), patch.object(acquire,"run") as commands:
                    with self.assertRaises(OSError):
                        acquire.base_dpkg(plan,root,acquire.Budget(1024))
                    commands.assert_not_called()
                self.assertEqual(len(calls),stop)
                self.assertEqual(list(root.iterdir()),[])

    def test_framed_incomplete_receipt(self):
        out=io.StringIO()
        with redirect_stdout(out):
            acquire.emit_receipt({"acquisition_complete":False,"dependency_admitted":False})
        header,body,end=out.getvalue().splitlines()
        decoded=base64.b64decode(body.split()[2])
        self.assertEqual(header.split()[3],hashlib.sha256(decoded).hexdigest())
        self.assertEqual(end,"ACQUISITION_MANIFEST_END INCOMPLETE")
        self.assertFalse(json.loads(decoded)["dependency_admitted"])

if __name__=="__main__":
    unittest.main(verbosity=2)
