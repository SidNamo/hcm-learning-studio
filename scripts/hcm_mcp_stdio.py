#!/usr/bin/env python3
"""hcm-mcp-stdio: stdio 만 지원하는 MCP 클라이언트를 HCM 의 /mcp(Streamable HTTP)로 잇는 어댑터.

환경변수 HCM_URL(기본 http://127.0.0.1:4000), HCM_TOKEN. `pip install mcp==2.4.1` 이 필요하다.
"""
import asyncio
import os
import sys

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import Server
from mcp.server.stdio import stdio_server


async def main():
    url, tok = os.environ.get("HCM_URL", "http://127.0.0.1:4000").rstrip("/"), os.environ.get("HCM_TOKEN")
    if not tok:
        sys.exit("HCM_TOKEN 이 필요합니다")
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {tok}"}, timeout=600, trust_env=False) as hc:
        async with Client(streamable_http_client(url + "/mcp", http_client=hc)) as up:
            async def list_tools(ctx, params):
                return await up.list_tools()

            async def call_tool(ctx, params):
                return await up.call_tool(params.name, params.arguments or {})
            s = Server("hcm-studio-stdio", version="1.0.0", on_list_tools=list_tools, on_call_tool=call_tool)
            async with stdio_server() as (r, w):
                await s.run(r, w, s.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
