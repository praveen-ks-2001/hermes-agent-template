"""Fixed, isolated-process runner. No gateway admission survives a process timeout."""
import json
import os
import sys
from pathlib import Path
from contextlib import redirect_stdout

def main():
    mode, output = sys.argv[1:3]
    task = sys.stdin.read(10000)
    if mode not in {"research","catalog_read","catalog"} or not task:
        return 2
    result = {"status":"failed","report":"CEO runner did not complete."}
    try:
        # Use the configured root CEO, never a named profile or the sticky profile selector.
        from agent.ssl_verify import install_truststore
        install_truststore()
        from dotenv import load_dotenv
        load_dotenv(Path(os.environ["HERMES_HOME"]) / ".env",override=False)
        from hermes_cli.config import load_config_readonly
        config=load_config_readonly()
        model_cfg=config.get("model",{})
        if not isinstance(model_cfg,dict):
            raise RuntimeError("model configuration unavailable")
        provider=model_cfg.get("provider")
        model=model_cfg.get("default")
        if provider not in {"openai-codex","openai-api"} or not isinstance(model,str) or not model:
            raise RuntimeError("primary provider/model unavailable")
        read_names={"store_overview","search_products","get_product","list_catalog_variants","query_catalog_graphql",
                    "low_stock","list_collections","collection_products","product_collections","search_categories",
                    "get_product_category","list_menus","get_menu","list_proposals","sales_report"}
        write_names={"propose_product_change","propose_catalog_graphql","propose_catalog_graphql_batch",
                     "propose_variant_prices","propose_product_titles","propose_collection_change",
                     "propose_collection_membership","propose_product_category","propose_menu_change"}
        selected=read_names | (write_names if mode=="catalog" else set())
        if mode!="research":
            from copy import deepcopy
            from fnmatch import fnmatchcase
            from tools.mcp.auth import suppress_interactive_oauth
            from tools.mcp.transport import _load_mcp_config
            from tools.mcp.manager import register_mcp_servers, _owner_secret_scope
            with _owner_secret_scope():
                source=_load_mcp_config().get("shopify")
            if not isinstance(source,dict) or source.get("enabled") is False:
                raise RuntimeError("Shopify MCP unavailable")
            cfg=deepcopy(source)
            policy=cfg.get("tools") or {}
            include=policy.get("include")
            exclude=policy.get("exclude") or []
            if include is not None:
                selected={n for n in selected if any(fnmatchcase(n,p) for p in include)}
            elif exclude:
                selected={n for n in selected if not any(fnmatchcase(n,p) for p in exclude)}
            if not selected:
                raise RuntimeError("No allowed catalog tools")
            cfg["tools"]={**policy,"include":sorted(selected),"prompts":False,"resources":False}
            cfg["lazy"]=False
            with suppress_interactive_oauth():
                register_mcp_servers({"shopify":cfg})
        from run_agent import AIAgent
        agent=AIAgent(provider=provider,requested_provider=provider,model=model,max_iterations=8,
            run_budget_seconds=195,reasoning_config={"effort":"low"},quiet_mode=True,
            enabled_toolsets=["web"] if mode=="research" else ["web","mcp-shopify"],
            disabled_toolsets=["terminal","file","code_execution","browser","delegation","cronjob",
                "connections","memory","session_search","kanban","skills","messaging","tool_search"],
            load_soul_identity=True,skip_memory=True,skip_background_review=True,
            platform="oneshot", max_tokens=4096)
        # Fail closed if any unexpected tool appears, even if a future version changes toolset behavior.
        available={item["function"]["name"] for item in agent.tools}
        allowed_web={"web_search","web_extract","web_crawl"}
        allowed_catalog={"mcp_shopify_"+name for name in selected}
        allowed=allowed_web | (allowed_catalog if mode!="research" else set())
        if not available.issubset(allowed):
            raise RuntimeError("unexpected tool surface")
        if mode!="research" and not available.intersection(allowed_catalog):
            raise RuntimeError("Shopify MCP unavailable")
        answer=agent.run_conversation(task)
        if isinstance(answer,dict):
            final=answer.get("final_response") or "No final response."
            result={"status":"complete" if answer.get("completed") else "incomplete","report":str(final)[:16000],
                    "api_calls":answer.get("api_calls")}
    except Exception as exc:
        # Error class only: detailed provider and tool errors can contain credentials.
        result={"status":"failed","report":"CEO runner failed ("+type(exc).__name__+"). No automatic retry."}
    try:
        fd=os.open(output,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"w") as stream: json.dump(result,stream,ensure_ascii=False)
    except OSError:
        return 3
    return 0 if result["status"] in {"complete","incomplete"} else 2

if __name__=="__main__":
    with redirect_stdout(sys.stderr):
        raise SystemExit(main())
