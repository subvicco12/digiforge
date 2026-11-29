"""Separately authorizable OCI diagnostic. Never calls the acquisition main."""
import json
import pathlib
import sys
import tempfile

import acquire

PLAN_SHA256 = "b032fb7de9df2d37e7b8b8c7b60a015201621e0901231583d7ad74563fe087b8"
BASE = "sha256:9a04f13b3f80ef056361e30868593b1cfd2279fe19e4081cb93a90bf56819d6a"
REGISTRY_BYTES = 256*1024**2

def main(plan_file):
    if acquire.digest(plan_file)!=PLAN_SHA256:
        return 64
    plan=json.loads(plan_file.read_bytes())
    if plan["ubuntu_platform_digest"]!=BASE:
        return 64
    budget=acquire.Budget(REGISTRY_BYTES)
    receipt={"base_pin":BASE,"sealed":False,"dependency_admitted":False,
             "native_execution_authorized":False}
    with tempfile.TemporaryDirectory(prefix="shop2-oci-only-") as work:
        try:
            _,base=acquire.at("OCI",lambda: acquire.base_dpkg(
                plan,pathlib.Path(work),budget))
            receipt.update(status="OBSERVED_ONLY",base=base)
            code=0
        except acquire.DiagnosticFailure as failure:
            receipt.update(status="INCOMPLETE",diagnostic=failure.observation)
            code=1
    print(json.dumps(receipt|{"registry_bytes_consumed":budget.consumed},
                     sort_keys=True,separators=(",",":")))
    return code

if __name__=="__main__":
    raise SystemExit(main(pathlib.Path(sys.argv[1])) if len(sys.argv)==2 else 64)
