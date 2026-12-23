"""언어별 컴파일·실행 방법. 실제 실행 파일이 있고 시험 실행을 통과한 언어만 available 이다."""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import tempfile

from .isolate import run

PROBE = {
    "python": 'import sys\nfor l in sys.stdin:\n    a=l.strip()\n    print(a)\n',
    "node": 'const L=require("fs").readFileSync(0,"utf8").split("\\n").filter(x=>x);for(const l of L)console.log(l);\n',
    "java": 'import java.util.*;\npublic class Main{public static void main(String[] a){Scanner s=new Scanner(System.in);while(s.hasNextLine())System.out.println(s.nextLine());}}\n',
    "csharp": 'using System;\nclass Program{static void Main(){string l;while((l=Console.ReadLine())!=null)Console.WriteLine(l);}}\n',
}
EXE = {"python": "python3", "node": "node", "java": "javac", "csharp": "dotnet"}
DOTNET_ENV = {"DOTNET_SYSTEM_GLOBALIZATION_INVARIANT": "1", "DOTNET_EnableDiagnostics": "0", "DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1", "DOTNET_GCHeapHardLimit": "0x10000000",
              "DOTNET_EnableWriteXorExecute": "0"}  # W^X 는 큰 임시 파일을 만들어 파일 크기 제한에 걸린다


def csc():
    """SDK 안의 Roslyn 컴파일러와 참조 어셈블리. MSBuild·NuGet 은 네트워크·전역 잠금이 필요해 쓰지 않는다."""
    root = os.path.dirname(os.path.realpath(shutil.which("dotnet")))
    c = sorted(glob.glob(root + "/sdk/*/Roslyn/bincore/csc.dll"))[-1]
    r = sorted(glob.glob(root + "/packs/Microsoft.NETCore.App.Ref/*/ref/net*"))[-1]
    return c, sorted(glob.glob(r + "/*.dll")), os.path.basename(r)


def execute(lang: str, source: str, stdin: str, seconds: float = 10.0) -> dict:
    """컴파일(필요하면) 후 실행. {phase, exit, stdout, stderr, …}."""
    if lang == "python":
        return {"phase": "run", **run(["python3", "-I", "-S", "-B", "{dir}/main.py"], {"main.py": source}, stdin, seconds=seconds)}
    if lang == "node":
        return {"phase": "run", **run(["node", "--max-old-space-size=256", "{dir}/main.js"], {"main.js": source}, stdin, seconds=seconds, mem=0)}
    d = tempfile.mkdtemp(prefix="build-")
    try:
        if lang == "java":
            m = re.search(r"public\s+class\s+(\w+)", source)
            n = m[1] if m else "Main"
            c = run(["javac", "-J-Xmx256m", "-encoding", "UTF-8", f"{n}.java"], {f"{n}.java": source}, seconds=40, mem=0, procs=256, cwd=d)
            if c["exit"]:
                return {"phase": "compile", **c}
            return {"phase": "run", "compile_ms": c["ms"], **run(["java", "-Xmx256m", "-Xss4m", "-XX:+UseSerialGC", "-XX:-UsePerfData", "-cp", d, n], {}, stdin, seconds=seconds, mem=0, procs=256, cwd=d)}
        if lang == "csharp":
            comp, refs, tfm = csc()
            rsp = "\n".join(["-nologo", "-optimize+", "-target:exe", "-out:app.dll", "-nostdlib+", "-langversion:latest", *(f'-r:"{x}"' for x in refs), "Program.cs"])
            v = tfm[3:] + ".0"
            conf = json.dumps({"runtimeOptions": {"tfm": tfm, "framework": {"name": "Microsoft.NETCore.App", "version": v}, "configProperties": {"System.Globalization.Invariant": True}}})
            c = run(["dotnet", comp, "-noconfig", "@build.rsp"], {"Program.cs": source, "build.rsp": rsp, "app.runtimeconfig.json": conf}, seconds=60, mem=0, procs=256, cwd=d, env=DOTNET_ENV)
            if c["exit"]:
                return {"phase": "compile", **c, "stderr": (c["stdout"] + c["stderr"])[-4000:]}
            return {"phase": "run", "compile_ms": c["ms"], **run(["dotnet", "app.dll"], {}, stdin, seconds=seconds, mem=0, procs=256, cwd=d, env=DOTNET_ENV)}
    finally:
        shutil.rmtree(d, ignore_errors=True)
    raise ValueError(lang)


def probe(lang: str) -> dict:
    if not shutil.which(EXE[lang]):
        return {"available": False, "reason": f"{EXE[lang]} 이(가) 설치돼 있지 않습니다"}
    r = execute(lang, PROBE[lang], "[1, 2]\n", 20)
    ok = r["exit"] == 0 and r["stdout"].strip() == "[1, 2]"
    return {"available": ok, "reason": None if ok else f"시험 실행 실패({r['phase']}): {(r['stderr'] or r['stdout'])[-300:]}", "ms": r["ms"]}
