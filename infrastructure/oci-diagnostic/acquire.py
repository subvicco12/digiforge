"""Public-only acquisition preparation. Output is an unsigned observation."""
import hashlib
import gzip
import base64
import lzma
import shutil
from http.client import IncompleteRead
import zipfile
import stat
import json
import pathlib
import re
import resource
import shlex
import subprocess
import sys
import tarfile
import urllib.parse
import urllib.request
import urllib.error

MAX_ASSET = 512 * 1024**2
MAX_TOTAL = 3 * 1024**3
APT_BUDGET = 1024**3
REGISTRY_BUDGET = 256*1024**2
GIT_BUDGET = 32*1024**2
APT_METADATA_BUDGET = 128*1024**2
HOSTS = {"www.php.net","keys.openpgp.org","wordpress.org","getcomposer.org",
         "registry.npmjs.org","cdn.playwright.dev","storage.googleapis.com",
         "playwright.download.prss.microsoft.com","codeload.github.com",
         "files.pythonhosted.org","develop.svn.wordpress.org"}
SHA = re.compile(r"[a-f0-9]{64}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+~-]*")
FPR = "C28D937575603EB4ABB725861C0779DC5C0A9DE4"

def require(condition):
    if not condition:
        raise ValueError("acquisition input or observation rejected")

def url_ok(url):
    u = urllib.parse.urlsplit(url)
    return u.scheme == "https" and u.netloc in HOSTS and bool(u.path) and not (u.query or u.fragment)

class CheckFailure(ValueError):
    def __init__(self,code):
        self.code=code

class DiagnosticFailure(ValueError):
    def __init__(self,observation):
        self.observation=observation

def check(condition, code):
    if not condition:
        raise CheckFailure(code)

def at(stage, fn, **identity):
    try:
        return fn()
    except DiagnosticFailure:
        raise
    except (CheckFailure, OSError, ValueError, KeyError, IndexError,
            subprocess.SubprocessError, tarfile.TarError, zipfile.BadZipFile) as error:
        status = None
        if isinstance(error,CheckFailure):
            code=error.code
        elif isinstance(error,urllib.error.HTTPError):
            code="HTTP_STATUS"
            status=error.code if type(error.code) is int and 400<=error.code<=599 else None
        elif isinstance(error,(TimeoutError,subprocess.TimeoutExpired)):
            code="TIMEOUT"
        elif isinstance(error,urllib.error.URLError):
            code="TRANSPORT"
        elif isinstance(error,zipfile.BadZipFile):
            code="ZIP_INVALID"
        elif isinstance(error,tarfile.TarError):
            code="TAR_INVALID"
        elif isinstance(error,json.JSONDecodeError):
            code="INVALID_JSON"
        elif isinstance(error,OSError):
            code="IO_FAILURE"
        else:
            code="VALIDATION"
        observation={"stage":stage,"code":code,**identity}
        if status is not None:
            observation["http_status"]=status
        raise DiagnosticFailure(observation) from None

class Budget:
    def __init__(self, maximum):
        self.remaining = maximum
        self.consumed = 0

    def charge(self, size):
        self.consumed += size
        self.remaining -= size
        check(self.remaining >= 0,"BUDGET_EXCEEDED")

class PublicRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, chain):
        self.chain = chain

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        source = urllib.parse.urlsplit(req.full_url).hostname
        dest = urllib.parse.urlsplit(newurl).hostname
        require(url_ok(newurl) and (source,dest) in {
            ("cdn.playwright.dev","storage.googleapis.com"),
            ("cdn.playwright.dev","playwright.download.prss.microsoft.com"),
        })
        require(len(self.chain)<3)
        self.chain.append(newurl)
        return super().redirect_request(req,fp,code,msg,headers,newurl)

def run(args, timeout=60):
    return subprocess.run(args, check=True, capture_output=True, timeout=timeout).stdout

def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
COMPOSER_EXPORT_SHA256 = "f4aafc812dee4bb0aa0e1817741cb089b06c7f40674ba0961e953b36e67ad686"

def stream_asset(opener, request, path, budget, maximum, *, approved_empty=False):
    actual=hashlib.sha256()
    size=0
    with opener.open(request,timeout=25) as response, path.open("xb") as output:
        while True:
            # Read at most one byte beyond an exhausted budget to detect overflow.
            allowance=max(0,min(maximum-size,budget.remaining))
            try:
                block=response.read(min(256*1024,allowance+1))
            except IncompleteRead as failure:
                budget.charge(len(failure.partial))
                raise CheckFailure("PARTIAL_BODY") from failure
            if not block:
                break
            budget.charge(len(block))
            size+=len(block)
            check(size<=maximum,"BODY_LIMIT")
            output.write(block)
            actual.update(block)
        if size == 0:
            check(approved_empty,"EMPTY_BODY")
            check(response.status==200 and response.geturl()==request
                  and response.headers.get("Content-Length") in (None,"0")
                  and response.headers.get("Content-Range") is None,"EMPTY_IDENTITY")
    return size,actual.hexdigest()

def stage_asset(item, path, budget, maximum=MAX_ASSET, opener=None, *, approved_empty=False):
    require(url_ok(item["url"]))
    chain=[item["url"]]
    opener=opener or urllib.request.build_opener(PublicRedirect(chain))
    if approved_empty and item.get("sha256")==EMPTY_SHA256:
        size,sha=stream_asset(opener,item["url"],path,budget,maximum,approved_empty=True)
    else:
        size,sha=stream_asset(opener,item["url"],path,budget,maximum)
    check(item.get("sha256") is None or sha==item["sha256"],"ASSET_DIGEST_MISMATCH")
    return {"name":item["name"],"bytes":size,"sha256":sha,"origins":chain,
            "status":"PIN_MATCH" if item.get("sha256") else "OBSERVED_ONLY"}

def php_signature(root):
    home = root / "gpg"
    home.mkdir(mode=0o700)
    args = ["gpg","--batch","--homedir",str(home)]
    run(args+["--import",str(root/"php-key")])
    keys = run(args+["--with-colons","--fingerprint","--list-keys"]).decode().splitlines()
    primary = [keys[i+1].split(":")[9] for i,k in enumerate(keys) if k.startswith("pub:") and keys[i+1].startswith("fpr:")]
    require(primary == [FPR])
    status = run(args+["--status-fd","1","--verify",str(root/"php-signature"),str(root/"php-source")]).decode()
    require(any(x.split()[2] == FPR for x in status.splitlines() if x.startswith("[GNUPG:] VALIDSIG ")))

def stage_svn(plan, root, budget):
    manifest=pathlib.Path("svn.sha256")
    at("SVN_MANIFEST",lambda: check(digest(manifest)==plan["svn_manifest_sha256"],"MANIFEST_DIGEST_MISMATCH"))
    lines=manifest.read_text().splitlines()
    require(len(lines)==908)
    out=root/"svn"
    out.mkdir()
    for ordinal,line in enumerate(lines,1):
        pin,name=line.split("  ",1)
        path=pathlib.PurePosixPath(name)
        require(SHA.fullmatch(pin) and not path.is_absolute() and ".." not in path.parts)
        dest=out/path
        dest.parent.mkdir(parents=True,exist_ok=True)
        asset={"name":name,"url":plan["svn_root"]+urllib.parse.quote(name,safe="/"),"sha256":pin}
        at("SVN_FILE",lambda: stage_asset(asset,dest,budget,16*1024**2,approved_empty=pin==EMPTY_SHA256),asset_index=ordinal)
    return {"source_root":plan["svn_root"],"manifest_sha256":digest(manifest),"files":len(lines)}

def git_object(kind,payload):
    return hashlib.sha1(f"{kind} {len(payload)}\0".encode()+payload).digest()

def zip_entries(path):
    files={}
    with zipfile.ZipFile(path) as archive:
        entries=archive.infolist()
        require(len(entries)<=2048 and sum(e.file_size for e in entries)<=GIT_BUDGET)
        prefixes=set()
        for entry in entries:
            name=pathlib.PurePosixPath(entry.filename)
            require(bool(name.parts) and not name.is_absolute() and ".." not in name.parts)
            prefixes.add(name.parts[0])
            if entry.is_dir():
                continue
            require(len(name.parts)>1)
            relative="/".join(name.parts[1:])
            require(relative not in files)
            mode=entry.external_attr>>16
            require(stat.S_IFMT(mode) in (0,stat.S_IFREG,stat.S_IFLNK))
            files[relative]=(b"120000" if stat.S_ISLNK(mode) else b"100755" if mode&0o111
                             else b"100644",git_object("blob",archive.read(entry)))
    require(len(prefixes)==1 and files)
    return files

def git_tree(files):
    root={}
    for path,blob in files.items():
        node=root
        parts=path.split("/")
        for part in parts[:-1]:
            node=node.setdefault(part,{})
            require(isinstance(node,dict))
        require(parts[-1] not in node)
        node[parts[-1]]=blob

    def build(node):
        items=[]
        for name,value in node.items():
            raw=name.encode()
            if isinstance(value,dict):
                items.append((raw+b"/", b"40000 "+raw+b"\0"+build(value)))
            else:
                mode,sha=value
                items.append((raw,mode+b" "+raw+b"\0"+sha))
        return git_object("tree",b"".join(item[1] for item in sorted(items)))
    return build(root).hex()

def composer_export_policy(commit,tree):
    path=pathlib.Path(__file__).with_name("composer-export.json")
    raw=path.read_bytes()
    require(hashlib.sha256(raw).hexdigest()==COMPOSER_EXPORT_SHA256)
    policy=json.loads(raw)
    require(policy["commit"]==commit and policy["tree"]==tree)
    return policy

def composer_source(plan, root, budget):
    item=plan["composer_source_only"]
    commit,tree=item["commit"],item["tree"]
    require(re.fullmatch(r"[0-9a-f]{40}",commit) and re.fullmatch(r"[0-9a-f]{40}",tree)
            and item["url"]=="https://codeload.github.com/doctrine/instantiator/zip/"+commit)
    path=root/"doctrine-source.zip"
    policy=at("COMPOSER_POLICY",lambda: composer_export_policy(commit,tree))
    record=at("COMPOSER_TRANSFER",lambda: stage_asset(item,path,budget,GIT_BUDGET))
    files=at("COMPOSER_ZIP",lambda: zip_entries(path))
    observed=at("COMPOSER_TREE",lambda: git_tree(files))
    at("COMPOSER_TREE",lambda: check(set(files)==set(policy["included"]),"EXPORT_PATH_MISMATCH"),
       observed_tree=observed,expected_tree=tree)
    omitted={name:(mode.encode(),bytes.fromhex(oid)) for name,(mode,oid) in policy["omitted"].items()}
    at("COMPOSER_TREE",lambda: check(not files.keys() & omitted.keys(),"EXPORT_PATH_MISMATCH"))
    reconstructed=at("COMPOSER_TREE",lambda: git_tree(files|omitted))
    at("COMPOSER_TREE",lambda: check(reconstructed==tree,"TREE_MISMATCH"),
       observed_tree=reconstructed,expected_tree=tree)
    return record|{"commit":commit,"tree":tree,"export_tree":observed,
                   "export_policy_sha256":COMPOSER_EXPORT_SHA256,
                   "status":"REVIEWED_EXPORT_FULL_TREE_MATCH"}

class RegistryRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        old=urllib.parse.urlsplit(req.full_url)
        new=urllib.parse.urlsplit(newurl)
        require(old.netloc=="registry-1.docker.io" and "/blobs/" in old.path
                and new.scheme=="https" and new.netloc in {
                   "production.cloudflare.docker.com",
                   "docker-images-prod.6aa30f8b08e16409b46e0173d6de2f56.r2.cloudflarestorage.com",
                } and not new.fragment)
        # Registry credentials are never forwarded to CDN redirects.
        return urllib.request.Request(newurl)

def base_dpkg(plan,root,budget):
    pin=plan["ubuntu_platform_digest"]
    require(re.fullmatch(r"sha256:[0-9a-f]{64}",pin))
    directory=root/"registry"
    directory.mkdir()
    endpoint="https://registry-1.docker.io/v2/library/ubuntu/"
    opener=urllib.request.build_opener(RegistryRedirect())
    def fetch(name,url,maximum,headers=None,pinned=None,size_expected=None):
        path=directory/name
        stage={"anonymous-token":"OCI_TOKEN","manifest":"OCI_MANIFEST",
               "config":"OCI_CONFIG","layer":"OCI_LAYER"}[name]
        size,sha=at(stage,lambda: stream_asset(opener,urllib.request.Request(url,headers=headers or {}),path,budget,maximum))
        at(stage,lambda: check(pinned is None or "sha256:"+sha==pinned,"OCI_DIGEST_MISMATCH"))
        at(stage,lambda: check(size_expected is None or size==size_expected,"OCI_SIZE_MISMATCH"))
        return path,{"bytes":size,"sha256":sha,"source_url":url}
    try:
        token,_=fetch("anonymous-token","https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/ubuntu:pull",65536)
        credentials={"Authorization":"Bearer "+at("OCI_TOKEN",lambda: json.loads(token.read_bytes())["token"])}
        manifest,m=fetch("manifest",endpoint+"manifests/"+pin,1024*1024,
            credentials|{"Accept":"application/vnd.oci.image.manifest.v1+json,application/vnd.docker.distribution.manifest.v2+json"},pin)
        data=at("OCI_MANIFEST",lambda: json.loads(manifest.read_bytes()))
        at("OCI_MANIFEST",lambda: check(len(data["layers"])==1,"LAYER_COUNT"))
        def blob(name,descriptor,maximum):
            d,s=descriptor["digest"],descriptor["size"]
            require(re.fullmatch(r"sha256:[0-9a-f]{64}",d) and 0<s<=maximum)
            return fetch(name,endpoint+"blobs/"+d,maximum,credentials,d,s)
        config,c=at("OCI_CONFIG",lambda: blob("config",data["config"],1024*1024))
        cfg=at("OCI_CONFIG",lambda: json.loads(config.read_bytes()))
        at("OCI_CONFIG",lambda: check(cfg["os"]=="linux" and cfg["architecture"]=="amd64","WRONG_PLATFORM"))
        layer,l=at("OCI_LAYER",lambda: blob("layer",data["layers"][0],128*1024**2))
        def read_status():
            status=None
            expanded=0
            with gzip.open(layer,"rb") as uncompressed:
                # Cap total expansion independently of the compressed transfer.
                class Limited:
                    def read(self,n):
                        nonlocal expanded
                        result=uncompressed.read(min(n,max(1,256*1024**2-expanded+1)))
                        expanded+=len(result)
                        require(expanded<=256*1024**2)
                        return result
                with tarfile.open(fileobj=Limited(),mode="r|") as tar:
                    for entry in tar:
                        if entry.name.lstrip("./")=="var/lib/dpkg/status":
                            require(status is None and entry.isfile() and entry.size<=16*1024**2)
                            status=tar.extractfile(entry).read()
            check(bool(status),"INSTALLED_STATUS_MISSING")
            return status
        status=at("OCI_INSTALLED_STATUS",read_status)
        return status,{"manifest":m,"config":c,"layer":l,"platform":"linux/amd64",
                       "installed_status_sha256":hashlib.sha256(status).hexdigest()}
    finally:
        # No Docker daemon, image tags, or partially pulled layers are created.
        shutil.rmtree(directory)

def release_index_hashes(clear):
    require(re.search(r"^Codename: noble$",clear,re.M))
    lines=clear.split("\nSHA256:\n",1)[1].splitlines()
    out={}
    for line in lines:
        if not line.startswith(" "):
            break
        sha,size,name=line.split()
        require(SHA.fullmatch(sha) and name not in out)
        out[name]=(sha,int(size))
    return out

def index_packages(path):
    records=[]
    with lzma.open(path,"rt",encoding="utf-8") as stream:
        record={}
        for line in stream:
            if not line.strip():
                if {"Filename","Package","Version","Architecture","SHA256","Size"}<=record.keys():
                    records.append(record)
                record={}
            elif not line[0].isspace() and ": " in line:
                key,value=line.rstrip().split(": ",1)
                record[key]=value
        if {"Filename","Package","Version","Architecture","SHA256","Size"}<=record.keys():
            records.append(record)
    return records

def validate_apt_graph(graph,base):
    require(graph["complete"] is True and graph["base"]==base
            and SHA.fullmatch(graph["keyring_sha256"]) and bool(graph["requested_roots"]))
    releases={r["id"]:r for r in graph["releases"]}
    indexes={i["id"]:i for i in graph["indexes"]}
    require(len(releases)==len(graph["releases"])==3 and len(indexes)==len(graph["indexes"])==6)
    for item in indexes.values():
        release=releases.get(item["release"])
        require(release and release["sha256"]==item["release_sha256"]
                and release["suite"]==item["suite"] and release["signature_verified"] is True
                and item["architecture"]=="amd64" and SHA.fullmatch(item["sha256"]))
    packages=graph["packages"]
    require(graph["selected_count"]==len(packages)==len({x["package"] for x in packages}) and packages)
    for pkg in packages:
        require(SHA.fullmatch(pkg["sha256"]) and pkg["architecture"] in {"all","amd64"}
                and pkg["archive_path"].startswith("pool/") and pkg["bytes"]>0
                and bool(pkg["parents"]))
        for parent in pkg["parents"]:
            index=indexes.get(parent["index"])
            require(index and parent["sha256"]==index["sha256"])

def apt_candidate(plan,root,status,base,metadata_budget,package_budget):
    snapshot=plan["snapshot"]
    require(snapshot=="https://snapshot.ubuntu.com/ubuntu/20261129T000000Z/")
    apt=root/"apt"
    for directory in ("lists/partial","archives/partial","empty","repository"):
        (apt/directory).mkdir(parents=True,exist_ok=True)
    repository=apt/"repository"
    (apt/"status").write_bytes(status)
    keyring=pathlib.Path("/usr/share/keyrings/ubuntu-archive-keyring.gpg")
    keyring_sha=digest(keyring)
    signer="F6ECB3762474EDA9D21B7022871920D1991BC93C"
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*args,**kwargs):
            raise ValueError("APT redirect denied")
    opener=urllib.request.build_opener(NoRedirect())
    releases,indexes,package_index=[],[],{}
    suites=("noble","noble-updates","noble-security")
    for suite in suites:
        directory=repository/"dists"/suite
        directory.mkdir(parents=True)
        src=snapshot+"dists/"+suite+"/InRelease"
        path=directory/"InRelease"
        size,sha=stream_asset(opener,src,path,metadata_budget,2*1024**2)
        clear=directory/"clear.txt"
        verified=run(["gpgv","--status-fd","1","--keyring",str(keyring),"--output",str(clear),str(path)])
        require(("[GNUPG:] VALIDSIG "+signer+" ").encode() in verified)
        hashes=release_index_hashes(clear.read_text())
        releases.append({"id":suite,"suite":suite,"source_url":src,"sha256":sha,
                         "bytes":size,"signer":signer,"signature_verified":True})
        clear.unlink()
        for component in ("main","universe"):
            name=component+"/binary-amd64/Packages.xz"
            src=snapshot+"dists/"+suite+"/"+name
            path=directory/name
            path.parent.mkdir(parents=True)
            pin,size_expected=hashes[name]
            size,index_sha=stream_asset(opener,src,path,metadata_budget,size_expected)
            require((index_sha,size)==(pin,size_expected))
            index_id=suite+"/"+component
            indexes.append({"id":index_id,"suite":suite,"component":component,"architecture":"amd64",
                            "release":suite,"release_sha256":sha,"source_url":src,
                            "sha256":index_sha,"bytes":size})
            for package in index_packages(path):
                key=(package["Filename"],int(package["Size"]))
                package_index.setdefault(key,[]).append((index_id,index_sha,package))
    (apt/"sources.list").write_text("".join(
       f"deb [arch=amd64 signed-by={keyring}] {repository.as_uri()} {suite} main universe\n"
       for suite in suites))
    opts={"Dir::Etc::sourcelist":str(apt/"sources.list"),"Dir::Etc::sourceparts":str(apt/"empty"),
          "Dir::State::lists":str(apt/"lists"),"Dir::State::status":str(apt/"status"),
          "Dir::Cache::archives":str(apt/"archives"),"Dir::Cache::pkgcache":"",
          "Dir::Cache::srcpkgcache":"","Dir::Etc::parts":str(apt/"empty"),"Dir::Etc::main":"/dev/null",
          "APT::Update::Error-Mode":"any","APT::Architecture":"amd64",
          "APT::Get::AllowUnauthenticated":"false","Acquire::AllowInsecureRepositories":"false",
          "Acquire::Languages":"none","Acquire::Retries":"0","Acquire::GzipIndexes":"true",
          "Acquire::IndexTargets::deb::DEP-11::DefaultEnabled":"false"}
    cmd=["apt-get"]+[v for k,val in opts.items() for v in ("-o",k+"="+val)]
    run(cmd+["update"],90)
    roots=["build-essential","pkg-config","gpgv","libxml2-dev","libsqlite3-dev",
           "libonig-dev","libssl-dev","libcurl4-openssl-dev","zlib1g-dev","libzip-dev",
           "libpng-dev","libjpeg-dev","libfreetype6-dev","libicu-dev","libfcgi-bin",
           "unzip","nodejs","python3.12","python3.12-venv","ca-certificates","fonts-liberation",
           "libnss3","libatk1.0-0t64","libatk-bridge2.0-0t64","libgtk-3-0t64","libgbm1",
           "libasound2t64","libxcomposite1","libxdamage1","libxrandr2","libdrm2"]
    roots += [f"{name}=1:10.11.13-0ubuntu0.24.04.1" for name in
              ("mariadb-server","mariadb-client","mariadb-server-core","mariadb-client-core","mariadb-common")]
    listing=run(cmd+["-y","--no-install-recommends","--download-only","--print-uris","install",*roots],90).decode()
    require(not re.search(r"^Remv ",run(cmd+["-s","--no-install-recommends","install",*roots],90).decode(),re.M))
    planned={}
    for line in listing.splitlines():
        if not line.startswith("'"):
            continue
        uri,filename,size,_=shlex.split(line)
        parsed=urllib.parse.urlsplit(uri)
        relative=pathlib.Path(urllib.parse.unquote(parsed.path)).relative_to(repository).as_posix()
        require(parsed.scheme=="file" and not parsed.netloc and relative.startswith("pool/")
                and ".." not in pathlib.PurePosixPath(relative).parts
                and re.fullmatch(r"[A-Za-z0-9._+~%-]+",filename) and filename not in planned)
        planned[filename]=(int(size),relative)
    require(planned and len(planned)<=320 and sum(size for size,_ in planned.values())<=package_budget.remaining)
    result=[]
    for name,(size,relative) in sorted(planned.items()):
        matches=package_index[(relative,size)]
        material={(row["Package"],row["Version"],row["Architecture"],row["SHA256"]) for _,_,row in matches}
        require(len(material)==1)
        package,version,architecture,pin=material.pop()
        src=snapshot+urllib.parse.quote(relative,safe="/")
        path=apt/"archives"/name
        actual,sha=stream_asset(opener,src,path,package_budget,min(size,MAX_ASSET))
        require((actual,sha)==(size,pin))
        identity=run(["dpkg-deb","--show","--showformat","${Package}\t${Version}\t${Architecture}",str(path)]).decode()
        require(identity==f"{package}\t{version}\t{architecture}")
        result.append({"name":name,"package":package,"version":version,"architecture":architecture,
                       "archive_path":relative,"sha256":sha,"bytes":size,"source_url":src,
                       "parents":[{"index":i,"sha256":p} for i,p in sorted({(i,p) for i,p,_ in matches})]})
    graph={"complete":True,"base":base,"keyring_sha256":keyring_sha,"requested_roots":roots,
           "releases":releases,"indexes":indexes,"packages":result,"selected_count":len(result)}
    validate_apt_graph(graph,base)
    return graph

def main():
    pin, destination=sys.argv[1:]
    require(SHA.fullmatch(pin) and digest(pathlib.Path("plan.json"))==pin)
    resource.setrlimit(resource.RLIMIT_FSIZE,(MAX_ASSET,MAX_ASSET))
    plan=json.loads(pathlib.Path("plan.json").read_bytes())
    require(plan["schema"]==1 and plan["php_signer"]==FPR and len(plan["assets"])<=64)
    root=pathlib.Path(destination).resolve()
    assets=root/"assets"
    assets.mkdir(mode=0o700)
    seen=set()
    records=[]
    http,registry,git,apt_meta,apt_deb=(Budget(n) for n in
      (MAX_TOTAL,REGISTRY_BUDGET,GIT_BUDGET,APT_METADATA_BUDGET,APT_BUDGET))
    for item in plan["assets"]:
        name=item["name"]
        require(NAME.fullmatch(name) and name not in seen)
        seen.add(name)
        destination=assets/name
        start=http.consumed
        try:
            record=stage_asset(item,destination,http)
        except (OSError,ValueError):
            record={"name":name,"bytes_consumed":http.consumed-start,"status":"BLOCKED_FETCH_OR_PIN"}
            destination.unlink(missing_ok=True)
        records.append(record)
        if http.remaining<0:
            break

    diagnostics={}
    def attempt(stage,fn):
        try:
            return at(stage,fn),True
        except DiagnosticFailure as failure:
            diagnostics[stage]=failure.observation
            return None,False

    _,php_ok=attempt("PHP",lambda: php_signature(assets))
    composer,composer_ok=attempt("COMPOSER",lambda: composer_source(plan,root,git))
    svn,svn_ok=attempt("SVN",lambda: stage_svn(plan,assets,http)) if http.remaining>=0 else (None,False)
    base_result,base_ok=attempt("OCI",lambda: base_dpkg(plan,root,registry))
    status,base=base_result if base_ok else (None,None)
    apt,apt_ok=attempt("APT",lambda: apt_candidate(plan,root,status,base,apt_meta,apt_deb)) if base_ok else (None,False)
    if not base_ok:
        diagnostics["APT"]={"stage":"APT","code":"SKIPPED_BASE_UNAVAILABLE"}
    if http.remaining<0 and "SVN" not in diagnostics:
        diagnostics["SVN"]={"stage":"SVN","code":"SKIPPED_HTTP_BUDGET"}
    complete=php_ok and composer_ok and svn_ok and apt_ok and len(records)==len(plan["assets"]) and all(
        item["status"]!="BLOCKED_FETCH_OR_PIN" for item in records)
    receipt={"schema":2,"plan_sha256":pin,"ubuntu_platform_digest":plan["ubuntu_platform_digest"],
             "base":base,"php_signature_verified":php_ok,"php_signer":FPR if php_ok else None,
             "svn":svn,"files":records,"composer_source":composer,"apt":apt,
             "bytes_consumed":{k:v.consumed for k,v in
                zip(("public_http","registry","git_archive","apt_metadata","apt_packages"),
                    (http,registry,git,apt_meta,apt_deb))},
             "diagnostics":diagnostics,"section_complete":{"base":base_ok,"php":php_ok,"svn":svn_ok,"composer_source":composer_ok,"apt":apt_ok},
             "acquisition_complete":complete,"dependency_admitted":False,"sealed":False,
             "native_execution_authorized":False}
    emit_receipt(receipt)
    if not complete:
        raise SystemExit(1)

def emit_receipt(receipt):
    raw=json.dumps(receipt,sort_keys=True,separators=(",",":")).encode()
    require(len(raw)<=384*1024)
    parts=[base64.b64encode(raw[i:i+8192]).decode() for i in range(0,len(raw),8192)]
    print("ACQUISITION_MANIFEST_BEGIN",len(raw),len(parts),hashlib.sha256(raw).hexdigest())
    for i,part in enumerate(parts,1):
        print("ACQUISITION_MANIFEST_PART",i,part)
    print("ACQUISITION_MANIFEST_END", "COMPLETE" if receipt["acquisition_complete"] else "INCOMPLETE")

if __name__=="__main__":
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError, tarfile.TarError):
        raise SystemExit(1) from None
