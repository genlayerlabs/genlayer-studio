import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest


@pytest.fixture
def lua_environment(tmp_path):
    lua = shutil.which("lua")
    if lua is None:
        pytest.skip("lua interpreter not available")

    (tmp_path / "lib-genvm.lua").write_text(
        textwrap.dedent(
            """
            local lib = {}

            function lib.log(_) end

            function lib.get_first_from_table(table)
              for key, value in pairs(table) do
                return { key = key, value = value }
              end
              return nil
            end

            lib.rs = {}

            function lib.rs.user_error(payload)
              error(
                payload.message
                .. "|" .. payload.causes[1]
                .. "|" .. tostring(payload.fatal),
                0
              )
            end

            function lib.rs.as_user_error(_) return nil end
            function lib.rs.json_stringify(_) return "{}" end
            function lib.rs.json_parse(_) return {} end

            return lib
            """
        )
    )
    (tmp_path / "lib-llm.lua").write_text(
        textwrap.dedent(
            """
            local llm = {}

            llm.providers = {
              ["provider-1"] = {
                models = {
                  ["model-1"] = {
                    use_max_completion_tokens = false,
                    meta = { config = {} },
                  },
                },
              },
            }
            llm.overloaded_statuses = {}
            llm.rs = {
              templates = {},
              exec_prompt_in_provider = function()
                error("provider should not be called", 0)
              end,
            }

            function llm.exec_prompt_transform(args)
              return {
                prompt = {
                  user_message = args.prompt,
                  images = {},
                  max_tokens = 0,
                  use_max_completion_tokens = false,
                },
                format = "text",
              }
            end

            return llm
            """
        )
    )

    return lua, tmp_path


def test_exec_prompt_rejects_blank_prompt_before_provider(lua_environment):
    lua, tmp_path = lua_environment
    test_script = tmp_path / "test_empty_prompt.lua"
    test_script.write_text(
        textwrap.dedent(
            f"""
            package.path = [[{tmp_path}/?.lua;]] .. package.path
            dofile([[{Path("backend/node/llm.lua").resolve()}]])

            local function assert_rejected(prompt)
              local ok, err = pcall(function()
                ExecPrompt({{ host_data = {{ studio_llm_id = "provider-1" }} }}, {{ prompt = prompt }}, 0)
              end)

              if ok then
                error("expected empty prompt to be rejected")
              end
              local err_str = tostring(err)
              if not string.find(err_str, "exec_prompt requires a non-empty prompt", 1, true) then
                error("missing empty prompt message: " .. err_str)
              end
              if not string.find(err_str, "EMPTY_PROMPT", 1, true) then
                error("missing EMPTY_PROMPT cause: " .. err_str)
              end
              if not string.find(err_str, "false", 1, true) then
                error("empty prompt should be non-fatal: " .. err_str)
              end
            end

            assert_rejected("")
            assert_rejected(" \\n\\t ")
            """
        )
    )

    subprocess.run(
        [lua, str(test_script)],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "key,message,expected,provider_calls",
    [
        ("price (USD)", "Return the price (USD) today", "mocked", 0),
        ("100%", "Return 100% of the result", "mocked", 0),
        ("[result]", "Return [result] now", "mocked", 0),
        ("value.json", "Return valueXjson", "provider", 1),
        ("missing", "Unmatched prompt", "provider", 1),
        ("", "Any prompt", "mocked", 0),
        # Pattern matching backtracks explosively here; literal lookup is cheap.
        ("a*a*a*a*a*a*a*a*b", "a" * 100, "provider", 1),
    ],
)
def test_mock_keys_are_literal_substrings(
    lua_environment, key, message, expected, provider_calls
):
    lua, tmp_path = lua_environment
    test_script = tmp_path / "test_mock_matching.lua"
    test_script.write_text(
        textwrap.dedent(
            f"""
            package.path = [[{tmp_path}/?.lua;]] .. package.path
            dofile([[{Path("backend/node/llm.lua").resolve()}]])
            local llm = require("lib-llm")
            local calls = 0
            llm.rs.exec_prompt_in_provider = function()
              calls = calls + 1
              return {{ data = "provider" }}
            end
            local ctx = {{ host_data = {{
              studio_llm_id = "provider-1",
              mock_response = {{ response = {{ [ [=[{key}]=] ] = "mocked" }} }},
            }} }}
            local result = ExecPrompt(ctx, {{ prompt = [=[{message}]=] }}, 0)
            assert(result.data == "{expected}", "unexpected response: " .. result.data)
            assert(calls == {provider_calls}, "unexpected provider calls: " .. calls)
            assert(result.consumed_gen == 0)

            -- A specific literal match still takes priority over the default.
            ctx.host_data.mock_response.response = {{
              [""] = "default",
              ["price (USD)"] = "specific",
            }}
            result = ExecPrompt(ctx, {{ prompt = "Return price (USD)" }}, 0)
            assert(result.data == "specific")
            result = ExecPrompt(ctx, {{ prompt = "Something else" }}, 0)
            assert(result.data == "default")
            assert(calls == {provider_calls})
            """
        )
    )
    subprocess.run(
        [lua, str(test_script)],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )


def test_provider_failures_exclude_credentials_from_errors_and_logs(lua_environment):
    lua, tmp_path = lua_environment
    script = (
        f"package.path = [[{tmp_path}/?.lua;]] .. package.path\n"
        + """
        dofile("backend/node/llm.lua")
        local llm = require("lib-llm")
        local lib = require("lib-genvm")
        local secret = "dummy-credential"
        local function check_safe(value)
          if type(value) == "table" then
            for _, item in pairs(value) do check_safe(item) end
          else
            assert(not string.find(tostring(value), secret, 1, true))
          end
        end
        lib.log = check_safe
        lib.rs.user_error = function(err) error(err, 0) end
        llm.providers.fallback = llm.providers["provider-1"]
        llm.rs.meta = {custom_providers = {
          ["provider-1"] = {url = "https://example.test/infer", key = secret}
        }}
        local authenticated, fallback_called
        lib.rs.request = function(_, request)
          authenticated = request.headers.Authorization == "Bearer " .. secret
            and request.url == "https://example.test/infer"
          return {status = 500, body = {error = secret}}
        end
        llm.rs.exec_prompt_in_provider = function()
          fallback_called = true
          error(secret, 0)
        end
        local ctx = {host_data = {studio_llm_id = "provider-1",
          fallback_llm_id = "fallback", unrelated = secret}}
        local ok, err = pcall(ExecPrompt, ctx, {prompt = "probe"}, 0)
        assert(authenticated and fallback_called)
        assert(not ok and err.fatal and err.causes[1] == "NO_PROVIDER_FOR_PROMPT")
        assert(err.ctx.primary_error.status == 500)
        assert(err.ctx.fallback_error.provider == "fallback")
        check_safe(err)

        lib.rs.request = function() error(secret, 0) end
        ok, err = pcall(ExecPrompt, ctx, {prompt = "probe"}, 0)
        assert(not ok and err.causes[1] == "NO_PROVIDER_FOR_PROMPT")
        check_safe(err)

        lib.rs.request = function()
          return {status = 200, body = {choices = {{message = {content = "ok"}}}}}
        end
        local answer = ExecPrompt(ctx, {prompt = "probe"}, 0)
        assert(answer.data == "ok" and answer.consumed_gen == 0)

        -- A negative comparison is a valid result, not a provider failure.
        llm.rs.templates.eq_comparative = {user = "compare", system = ""}
        lib.rs.json_parse = function() return {result = false} end
        fallback_called = false
        answer = ExecPromptTemplate(ctx, {template = "EqComparative"}, 0)
        assert(answer.data == false and answer.consumed_gen == 0)
        assert(not fallback_called)
    """
    )
    subprocess.run([lua, "-"], input=script, text=True, check=True, timeout=5)
