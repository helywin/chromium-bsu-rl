# 本地 DQN 和 PPO

本机已经保存了训练好的模型和镜像。启动 Docker Desktop 的 Linux 容器，在仓库根目录打开 PowerShell。下面两条命令复现从第一关连续玩满 1 小时的样本。演示种子选自开发集，换种子有可能提前结束。运行时容器断网。

```powershell
.\training\run.ps1 dqn -Fast -Trials 1 -Seed 1111002020
.\training\run.ps1 ppo -Fast -Trials 1 -Seed 1111002020
```

每条命令只开一个游戏实例。打完一关就进入下一关，耗尽生命时结束。按游戏每秒 50 tick 算，180,000 个原生 tick 正好是 1 小时。等待、切关、重置、训练和渲染时间都不算。最后一次决策可能多走 1 个 tick。

终端最后一行是本次输出目录。查看其中的 `summary.json` 和 `levels.jsonl`，可以核对实际 tick、耗时、过关记录、重开次数和最长单局时间。游戏有三组循环关卡，每过一关都会按原有逻辑提升难度，直至达到上限。

默认由 PyTorch 选动作。`-Fast` 把相同的网络权重一次传给 [原生推理代码](fast_policy.h)，每次最多连续计算 4,096 个 tick，决策间隔不变。DQN 只比较优势分数，PPO 只运行策略网络。浮点累加顺序不同，动作分值非常接近时可能选出不同方向，复现实验时要同时记录种子、权重和推理方式。报告中的耗时从游戏实例启动前开始，到游戏进程退出为止，不含 Docker、Python 启动和模型加载。

## 两种控制方式

两个模型都以三个方向为动作空间。每次决策持续两个 tick，持续向下移动，模型负责选左、保持或右。三种方向都能通过原游戏的键盘接口输入。

- **基础控制**是训练时使用的方式。每两帧点射一次，三个方向始终可选。下面的两条命令会使用它们各自在基础控制下跑满 1 小时的种子。
- **默认辅助控制**在推理时使用同一份权重。限量补给生效时，只在接近目标的横向范围时点射。筛选目标时更重视横向距离，较早考虑即将错过的补给。需要拦截下落敌机时，三个方向都能选。其他情况下，[控制代码](controls.h) 根据当下的弹道和惯性估计未来 8 帧的受伤风险。它保留风险最低的方向，由网络在这些方向中选择。估算忽略新生成的物体和撞击造成的位移。没有预先运行游戏或读取随机数。

```powershell
.\training\run.ps1 dqn -BasicControls -Fast -Trials 1 -Seed 1111000356
.\training\run.ps1 ppo -BasicControls -Fast -Trials 1 -Seed 1111003209
```

多关报告的 `assisted` 字段和首关评估报告会标明控制方式。任何评估和录像都可以加 `-BasicControls`。训练固定使用基础控制。对比网络时保持控制方式、推理引擎、种子和时长一致。

## 连续生存和第一关测试

```powershell
# 不指定 -Trials 时，耗尽生命后换下一个种子重开，直到累计 1 小时
.\training\run.ps1 dqn
.\training\run.ps1 ppo

# 每个种子最多 1 小时，每局独立统计，耗尽生命就停
.\training\run.ps1 dqn -Fast -Trials 512 -Seed 3200000000
.\training\run.ps1 ppo -Fast -Trials 512 -Seed 3200000000

# 只测第一关，记录每次决策和一份可回放的样本
.\training\run.ps1 dqn -Mode evaluate -Episodes 192 -Seed 2200000000
.\training\run.ps1 ppo -Mode evaluate -Episodes 192 -Seed 2200000000

# 录制指定种子的第一关，不会在 Windows 桌面弹窗
.\training\run.ps1 dqn -Mode video -Seed 1111002020
.\training\run.ps1 ppo -Mode video -Seed 1111002020

# 录制多关游戏，满一小时或耗尽生命时停止
.\training\run.ps1 dqn -Mode video -Seed 1111002020 -Ticks 180000
.\training\run.ps1 ppo -Mode video -Seed 1111002020 -Ticks 180000
```

- 指定 `-Trials` 后，每局独立计算预算，不能把多局时长拼成一局。`survived` 只统计到达预算且没有 Game Over 的局数。游戏内可以正常损失和获得备用生命。
- `evaluate` 每次从第一关开始，遇到 `level_over` 或 `hero_dead` 就结束该局。默认至少 32 局、合计至少 1 小时，完成最后一局再停。和多关模式的生存时间分开看。
- `video` 不传 `-Ticks` 会先运行模型，再用原游戏逐 tick 回放首关并核对结果。每 4 个 tick 取一帧，生成无声 4 倍速的 `first-level-4x.mp4`。
- `video -Ticks 180000` 使用原生推理，边玩边录，约每 10 个 tick 取一帧，生成无声 10 倍速的 `campaign-10x.mp4`。过关时保留同一局状态。两种录像都在独立 Xvfb 虚拟屏幕上运行原生 SDL/OpenGL，分辨率 640×480，50 帧每秒。录像需要显示服务，评估和训练不需要。
- 用 `-Ticks` 设定预算。训练至少需要 180,000 tick。单个游戏的实际推进量以原生返回值为准。
- 默认模型是 `artifacts/training/models/dqn.pt` 和 `artifacts/training/models/ppo.pt`。源代码、构建产物和权重分开保存，Git 忽略整个 `artifacts/`。

## 从头训练

```powershell
.\training\run.ps1 dqn -Mode train
.\training\run.ps1 ppo -Mode train
```

训练需要 Docker 能访问 NVIDIA 显卡。PyTorch 在 CUDA 上更新权重，原生游戏、收集动作的小网络和验收推理在 CPU 上运行。默认从第一关开始，DQN 训练 1,000 万 tick，PPO 训练 1,400 万 tick。每次运行新建 `artifacts/training/runs/` 下的时间戳目录，保留已交付的模型。

`training.jsonl` 记录每批采样、训练和定期验证。`checkpoints/` 按实际训练 tick 保存权重。`best.pt` 先按 32 个验证种子的首关通过数选择，平手时比较平均掉命数和击毁数。`last.pt` 是训练结束的权重。两者都可推理，不含优化器和经验池。多关测试能进一步区分首关同分的权重。

```powershell
# 用刚训练的模型跑游戏。把路径换为上面命令打印的目录
.\training\run.ps1 ppo -Checkpoint .\artifacts\training\runs\本次训练目录\best.pt

# 使用本机第一轮的 PPO 权重加练后期关卡。只在训练模式下允许设置起始关
.\training\run.ps1 ppo -Mode train -Checkpoint .\artifacts\training\agile\ppo\checkpoints\6004587.pt -StartLevels 1,6,8,9,10 -Ticks 4800000 -Seed 81907
```

加练会新建优化器和经验池，学习率从原来的五分之一开始。每次重置后，根据该局种子轮换起始关卡。原生进程只在第一个动作之前接受训练起始关设置，切到起始关不会增加分数、游戏时间或通过关卡数。所有验证、测试和录像都从第一关开始。

训练种子小于 1,000,000,000。首关验证从 1,000,000,000 开始，多关选模从 1,111,000,000 开始。最早一批首关和多关测试分别从 2,000,000,000 和 3,000,000,000 开始。调整控制方式之后的独立测试从 2,200,000,000 和 3,200,000,000 开始。修改种子时注意分开这几组。

交付的 DQN 来自 `artifacts/training/agile/dqn/last.pt`，实际训练 10,002,095 tick。PPO 来自 `artifacts/training/agile/ppo/checkpoints/14007922.pt`，训练 14,007,922 tick。两者都从头训练，种子为 71807。加练版本参加过多关选模，最终采用的两份模型都来自第一轮。模型只保存推理所需参数和训练元数据，CUDA 重训不保证逐位复现权重。

## 加速方式

[build.sh](build.sh) 先调用仓库的 [原生构建脚本](../scripts/build_chromium_rl.sh)。[worker.mk](worker.mk) 用相同的游戏目标文件单独链接 [worker.cpp](worker.cpp)，把 JSON 快照传输换成本机二进制管道。标准可执行文件和公共 Python 客户端保持原样。

- 每局用独立的原生进程、种子和临时状态目录。训练关闭显示、渲染和音频，不需要桌面或 Xvfb。并行收集 32 局，批量推理。
- 所有移动、碰撞、掉落、计分、伤害和复活都经过原生游戏逻辑。首关的 `episodes.jsonl` 中，动作 0、1、2 表示向左下、向下、向右下并在首帧点射，3、4、5 表示相同方向且不点射。最后一步遇到终止时可能只有一帧。
- 策略使用 80 个特征。包括自身状态、最多 4 个敌机、2 个道具、短期碰撞风险、即将经过的补给或敌机相对位置，以及不同方向的惯性预测。不可见的空槽填零。特征是对当前状态的有损提取，预测只用当前状态和过去的射击记录。没有提前运行未来的游戏帧。
- 奖励包含击毁、命中、对齐、补给和过关，扣除漏敌、受伤和掉命。游戏本身会给漏掉的道具加分，因此奖励没有直接使用分数增量。评估记录的是原生分数。
- 过关通过原生 `Global::gotoNextLevel()` 继续。切关时检查分数、生命和事件计数。训练按设定的最大关数截断，正常多关运行没有这个上限。

[agents.py](agents.py) 包含两个独立学习器。Dueling Double DQN 使用 5 步回报、131,072 条经验的均匀回放池和独立目标网络，每 250 次更新同步目标。PPO 采用独立的策略和价值网络、GAE、0.2 的裁剪范围，每批做 5 轮更新。两者都使用两层 128 单元的全连接网络。评估时直接选网络分值最高的方向。

## 原版复核和重建

在 Linux 项目目录或容器内，用标准游戏的 JSON 接口按单 tick 重放第一关。命令会逐局核对时长、结束原因、分数、击毁、漏敌、掉命、拾取和射击击毁数。原有 JSON 协议在过关时停止，多关运行的证据见单独的关卡日志。

```bash
.venv/bin/python -m training.replay artifacts/training/final/dqn/eval/episodes.jsonl --ticks 180000
.venv/bin/python -m training.replay artifacts/training/final/ppo/eval/replay.json --render --speed 4
```

第一条完全无显示。第二条需要可用的 SDL/OpenGL 显示环境。省略 `--render` 可在没有显示器的环境中核对记录。

在其他机器上，从仓库根目录构建两个镜像，再复制权重到上述位置或重新训练。首次构建需要下载依赖。容器内使用隔离的 `.venv`。

```powershell
docker build -t chromium-bsu-rl:local .
docker build -f training/Dockerfile -t chromium-bsu-rl-train:local .
```

本机另有已装好依赖的基础镜像，可以离线重建训练镜像。

```powershell
docker build --network none --build-arg BASE_IMAGE=chromium-train-deps:local -f training/Dockerfile -t chromium-bsu-rl-train:local .
docker run --rm --network none chromium-bsu-rl-train:local unittest training.test_agents training.test_native -v
```

如直接在具备原生构建依赖的 Linux 上运行，使用项目虚拟环境安装 [requirements.txt](requirements.txt)，再运行 `bash training/build.sh`。新增桥接代码沿用 [游戏许可](../game/COPYING)。
