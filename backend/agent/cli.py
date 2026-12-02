"""命令行调试入口：直接跟智能体对话，不经网页。

改提示词、调模型时用它验证最快——省掉前端那一层，出问题立刻能看到异常栈。
用法：python -m agent.cli，输入 exit / quit / 退出 结束。

只带最近 10 条记忆（够试聊又不至于把上下文撑爆）；网页端那边走的是
memory/store.py 的正式记忆，两者互不干扰。
"""

from agent.builder import build_agent

_HISTORY_KEEP = 10
# 命令行里只留最近几轮，够试聊又不至于把上下文撑爆


def main() -> None:
    agent = build_agent()
    history: list[tuple[str, str]] = []

    print("GM已就绪，输入 exit 退出")
    while True:
        text = input("> ").strip()
        if text.lower() in ("exit", "quit", "退出"):
            break
        if not text:
            continue

        history.append(("user", text))
        history = history[-_HISTORY_KEEP:]

        try:
            result = agent.invoke({"messages": history})
        except Exception as exc:  # noqa: BLE001 — 命令行调试要看到异常本身
            print(f"[错误] Agent 调用失败: {exc}")
            history.pop()  # 失败就把这条用户消息撤回，别让上下文里留着没答的问题
            continue

        last = result["messages"][-1]
        usage = getattr(last, "usage_metadata", None) or {}
        print("GM:", last.content)
        history.append(("assistant", last.content))

        print(f"输出 tokens：{usage.get('output_tokens', 'N/A')}")  # 模型生成了多少
        print(f"输入 tokens：{usage.get('input_tokens', 'N/A')}")  # 上下文塞了多少
        print(f"总消耗 tokens：{usage.get('total_tokens', 'N/A')}")


if __name__ == "__main__":
    main()