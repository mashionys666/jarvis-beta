# Jarvis Worker

## 架构 · Architecture

主管家通过签名的本机控制接口提交工单。Worker 将任务排入独立 SQLite 队列，发现已安装的 Python 管线，执行后保存状态与结果。模板可以离线运行。

The signed loopback control endpoint queues jobs in the worker’s SQLite database. The daemon discovers installed pipelines and records their results. The example counts lines and words locally.

## 单向权限隔离 · Privilege diode

控制端仅接收经过模式校验的计数、状态和工单号。详细报告保留在 Worker 一侧。模型调用受 Worker 独立配额、模型白名单和预算限制。管线属于受信任的本机 Python 代码，处理不可信程序时应使用现有 AppContainer 执行器。

The control client accepts only validated status fields, counters and job IDs. Detailed results stay on the worker side. Worker runners enforce their own model allowlist, quotas and spending limits. Pipeline modules execute as trusted local code. Use the existing AppContainer runner for untrusted programs.

## 接入新管线 · Add a pipeline

1. 复制 `worker/pipelines/custom_template.py` 为 `worker/pipelines/word_count.py`。Copy the template into the same directory. Choose a 2–41 character name beginning with a lowercase ASCII letter, using lowercase letters, digits and underscores.
2. 实现 `run_pipeline(job, sandbox_dir, **kwargs)` 并返回 `PipelineResult`。Read inputs from `job["payload"]`, use the job-specific sandbox directory for scratch files, and return a summary and structured metadata. Supported statuses are `completed`, `awaiting_boss`, `dropped` and `failed`.
3. 启动 Worker 后运行 `py -3 scripts/worker_ctl.py dispatch --kind word_count`。Dispatch by module name through the signed control client. To choose the default on the daemon, set `JARVIS_WORKER_DEFAULT_PIPELINE`. An installation with only the example uses `custom_template`.

在仓库根目录运行框架测试。Run the offline framework tests from the repository root with `py -3 -m unittest worker.test_worker_framework`.
