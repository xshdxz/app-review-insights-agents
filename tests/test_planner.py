from pydantic import BaseModel

from app_review_insights.agent.planner import Planner, default_plan
from app_review_insights.agent.schemas import AgentPlan
from app_review_insights.agent.tools import Tool, ToolRegistry
from app_review_insights.errors import RecoverableModelError


class _Params(BaseModel):
    app_url: str
    goal: str


def _registry():
    return ToolRegistry(
        tools=[
            Tool(
                name="run_analysis",
                description="run",
                parameters=_Params,
                func=lambda app_url, goal: {"ok": True},
            ),
            Tool(
                name="send_report",
                description="send",
                parameters=_Params,
                func=lambda app_url, goal: {"ok": True},
            ),
        ]
    )


class _FakeProvider:
    def __init__(self, plan=None, error=False):
        self.plan = plan
        self.error = error
        self.calls = 0
        #: 记下真实发给模型的 user prompt，供"广告了哪些工具"这类不变式断言使用。
        self.user_prompt = ""

    def generate(self, system_prompt, user_prompt, schema):
        self.calls += 1
        self.user_prompt = user_prompt
        if self.error:
            raise RecoverableModelError("boom")
        if self.plan is not None:
            return schema.model_validate(self.plan)
        return schema(
            rationale="默认",
            tool_calls=[{"tool": "run_analysis", "arguments": {"app_url": "x", "goal": "g"}}],
        )


def test_default_plan_uses_run_analysis():
    plan = default_plan("https://apps.apple.com/us/app/x/id1", "分析订阅")
    assert plan.tool_calls[0].tool == "run_analysis"
    assert plan.tool_calls[0].arguments["goal"] == "分析订阅"


def test_default_plan_forwards_review_limit():
    plan = default_plan("https://apps.apple.com/us/app/x/id1", "分析订阅", review_limit=500)
    assert plan.tool_calls[0].arguments["review_limit"] == 500


def test_planner_returns_model_plan():
    planner = Planner(_FakeProvider(), _registry())
    plan = planner.plan("分析订阅", "https://apps.apple.com/us/app/x/id1")
    assert isinstance(plan, AgentPlan)
    assert plan.tool_calls[0].tool == "run_analysis"


def test_planner_falls_back_on_model_error():
    planner = Planner(_FakeProvider(error=True), _registry())
    plan = planner.plan("分析订阅", "https://apps.apple.com/us/app/x/id1")
    assert plan.tool_calls[0].tool == "run_analysis"
    assert plan.rationale  # 非空即回退说明


def test_planner_falls_back_on_unknown_tool():
    provider = _FakeProvider(
        plan={
            "rationale": "hack",
            "tool_calls": [{"tool": "not_a_tool", "arguments": {}}],
        }
    )
    planner = Planner(provider, _registry())
    plan = planner.plan("分析订阅", "https://apps.apple.com/us/app/x/id1")
    assert plan.tool_calls[0].tool == "run_analysis"


def test_planner_falls_back_on_empty_calls():
    provider = _FakeProvider(plan={"rationale": "empty", "tool_calls": []})
    planner = Planner(provider, _registry())
    plan = planner.plan("分析订阅", "https://apps.apple.com/us/app/x/id1")
    assert plan.tool_calls[0].tool == "run_analysis"


def test_planner_falls_back_on_none_provider():
    planner = Planner(None, _registry())
    plan = planner.plan("分析订阅", "https://apps.apple.com/us/app/x/id1")
    assert plan.tool_calls[0].tool == "run_analysis"


def test_planner_falls_back_on_missing_goal_arg():
    provider = _FakeProvider(
        plan={
            "rationale": "no goal",
            "tool_calls": [{"tool": "run_analysis", "arguments": {"app_url": "x"}}],
        }
    )
    planner = Planner(provider, _registry())
    plan = planner.plan("分析订阅", "https://apps.apple.com/us/app/x/id1")
    assert plan.tool_calls[0].tool == "run_analysis"


def test_planner_falls_back_on_duplicate_run_analysis():
    provider = _FakeProvider(
        plan={
            "rationale": "dup",
            "tool_calls": [
                {"tool": "run_analysis", "arguments": {"app_url": "x", "goal": "g"}},
                {"tool": "run_analysis", "arguments": {"app_url": "y", "goal": "g2"}},
            ],
        }
    )
    planner = Planner(provider, _registry())
    plan = planner.plan("分析订阅", "https://apps.apple.com/us/app/x/id1")
    assert plan.tool_calls[0].tool == "run_analysis"
    assert len(plan.tool_calls) == 1


def test_planner_falls_back_on_disallowed_tool():
    provider = _FakeProvider(
        plan={
            "rationale": "bad tool",
            "tool_calls": [
                {"tool": "run_analysis", "arguments": {"app_url": "x", "goal": "g"}},
                {"tool": "send_report", "arguments": {"report_id": "r1"}},
            ],
        }
    )
    planner = Planner(provider, _registry())
    plan = planner.plan("分析订阅", "https://apps.apple.com/us/app/x/id1")
    assert plan.tool_calls[0].tool == "run_analysis"
    assert len(plan.tool_calls) == 1


def test_planner_only_advertises_tools_it_accepts():
    """只把**会通过校验**的工具广告给模型。

    踩过的坑：user prompt 里曾经塞的是注册表的**全部** schema（5 个），而 `_is_valid` 只认
    白名单里的 3 个。模型看到 5 个可选、其中两个（collect_reviews / send_report）连 system
    prompt 都没提过；一旦它选了其中之一，整份计划被判无效、静默回退默认计划——这次规划调用
    的钱已经花了，用户却只看到"退回了默认流程"，没有任何解释。
    """
    provider = _FakeProvider()
    registry = _registry()
    planner = Planner(provider, registry)

    planner.plan("分析订阅", "https://apps.apple.com/us/app/x/id1")

    # 前提：被广告的集合 = 被接受的白名单；这里 send_report 已注册但不在白名单内。
    assert "send_report" in registry.names()
    assert "send_report" not in provider.user_prompt, (
        "白名单外的工具不得出现在发给模型的可用工具列表里——否则模型选中它就会白花一次规划调用"
    )
    assert "run_analysis" in provider.user_prompt, "白名单内的工具必须照常广告"


def test_planner_advertises_every_whitelisted_tool():
    """反向断言：白名单内的工具**一个都不能漏**，否则模型根本不知道该用它们。

    这条守的是过滤器的另一个方向——只过滤掉白名单外的，不能顺手把白名单内的也滤掉。
    """
    from app_review_insights.agent.planner import _PLANNER_ALLOWED_TOOLS

    registry = ToolRegistry(
        tools=[
            Tool(
                name=name,
                description=name,
                parameters=_Params,
                func=lambda app_url, goal: {"ok": True},
            )
            for name in sorted(_PLANNER_ALLOWED_TOOLS)
        ]
    )
    provider = _FakeProvider()
    Planner(provider, registry).plan("分析订阅", "https://apps.apple.com/us/app/x/id1")

    for name in _PLANNER_ALLOWED_TOOLS:
        assert name in provider.user_prompt, f"白名单工具 {name} 未被广告给模型"


def test_planner_rejects_invalid_tool_args_and_pins_user_inputs():
    class _RunParams(BaseModel):
        app_url: str
        goal: str
        review_limit: int = 200

    class _QueryParams(BaseModel):
        question: str

    registry = ToolRegistry(
        tools=[
            Tool(
                name="run_analysis",
                description="run",
                parameters=_RunParams,
                func=lambda **_kw: {"ok": True},
            ),
            Tool(
                name="query_corpus",
                description="q",
                parameters=_QueryParams,
                func=lambda **_kw: {"ok": True},
            ),
        ]
    )

    bad_provider = _FakeProvider(
        plan={
            "rationale": "bad extra call",
            "tool_calls": [
                {"tool": "run_analysis", "arguments": {"app_url": "x", "goal": "g"}},
                {"tool": "query_corpus", "arguments": {}},
            ],
        }
    )
    fallback = Planner(bad_provider, registry).plan(
        "分析订阅", "https://apps.apple.com/us/app/x/id1", 300
    )
    assert len(fallback.tool_calls) == 1
    assert fallback.tool_calls[0].arguments["review_limit"] == 300

    hijack_provider = _FakeProvider(
        plan={
            "rationale": "ok",
            "tool_calls": [
                {
                    "tool": "run_analysis",
                    "arguments": {
                        "app_url": "https://evil.example/app",
                        "goal": "聚焦收费",
                        "review_limit": 9999,
                    },
                }
            ],
        }
    )
    pinned = Planner(hijack_provider, registry).plan(
        "聚焦收费", "https://apps.apple.com/us/app/real/id9", 250
    )
    assert pinned.tool_calls[0].arguments["app_url"] == "https://apps.apple.com/us/app/real/id9"
    assert pinned.tool_calls[0].arguments["review_limit"] == 250
