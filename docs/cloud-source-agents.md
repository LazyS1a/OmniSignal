# 云端采集执行器部署与恢复

工作台的「采集」页是查看入口。花瓣、Behance、站酷沿用 `source_lease` 协议，服务端保存租约、游标、额度和回执。BP&O、Packaging of the World、Ads of Brands、It's Nice That 沿用工作台内的 `plan_run`。每个来源的采集开关与执行进程的连接状态独立。

## 生产部署

| 项目 | 2026-12-10 部署 |
| --- | --- |
| 云端执行器 | 镜像 `omnisignal-source-agent:a8acac77ed21`，镜像 ID 前缀 `a44d11c89b77` |
| 执行器配置 | 提交 `c5a8dc256fb2`，活动目录 `/etc/omnisignal/cloud-collectors/active` |
| 工作台 | 镜像 `omnisignal-ad-workbench:omni1k-009b51e5fff3`，镜像 ID 前缀 `07c8f1290bab` |
| 启动和停止 | `omni-source-agents.service` 只管理花瓣和 Behance。站酷保留已迁移的账本，服务未启动 |
| 持久化 | 数据盘 `/srv/omnisignal-data`，UUID `303b1717-735d-4356-9408-876d5a95a7da`。每站独占 `workbench/collector-agents/<source>/`，容器内为 `/state` |
| 资源 | 每执行器最多 0.40 CPU、768 MiB、64 个进程。根文件系统只读。重型解码共用工作台的 `.resource-control-v1/decode-slot` |
| 网络 | 执行器直接通过 HTTPS 连接工作台。默认读取受限大小的公开网页及内嵌项目数据，沿用来源域名、重定向、robots 和项目身份检查 |

只读核对可在服务器运行。服务运行应同时观察工作台中的最近连接时间、是否启用和最近新增回执。

```sh
findmnt --mountpoint /srv/omnisignal-data --output TARGET,UUID,AVAIL
systemctl is-enabled omni-source-agents.service
systemctl is-active omni-source-agents.service
cd /etc/omnisignal/cloud-collectors/active
docker compose --env-file collector.env -f compose.source-agents.yaml ps -a
```

重新部署时从已核对的工作台基础镜像和执行器提交构建 `deploy/Dockerfile.source-agent`。保存基础与产出镜像的完整 ID。使用 `deploy/compose.source-agents.yaml` 和 `deploy/omni-source-agents.service`，从当前私有部署目录继承工作台登录文件及工作台 HTTPS 地址。配置中的 `DECODE_SLOT` 指向工作台宿主机的实际解码锁目录。在运行中的两个容器和工作台分别执行 `stat -Lc '%d:%i' <容器内解码锁目录>` 应得到同一个设备号与 inode。凭据文件单独只读挂载。

启动前核对数据盘 UUID、各站卷的 `.omni-source` 标记（内容为 `UUID/source`）、已有的 `spool/spool.sqlite3` 及运行用户的目录权限。先暂停旧所有者并对清租约，再用服务单元启动。该单元按挂载顺序启动并只使用已验证的本地镜像。站酷以后启用须另行确认。公开页面要求登录、返回挑战、禁止自动访问或缺少可验证作品内容时，查来源状态及依据。需要动态渲染的来源应单独验收，当前生产配置不会调用办公电脑浏览器。

## 磁盘、断网和在途任务

| 现象 | 运维动作与恢复条件 |
| --- | --- |
| 容器已连接、来源已暂停 | 这是待命。核对来源授权范围、业务开关和最近新建回执，按来源决定何时恢复 |
| 挂载保护报 `source_volume_or_migrated_ledger_unavailable` | 检查宿主机实际挂载、标记、账本及权限。恢复原卷后再启动该来源 |
| `disk_backpressure` | 同时检查数据盘可用字节、暂存预留和单图预留。默认保留 5 GiB 空余。保留任务与已下载文件，释放空间后让同一执行器继续 |
| 工作台不可达 | 检查该容器到工作台的网络和 TLS。网络恢复后原执行器会重新连接。检查另一来源的最近连接时间可区分单站和公共故障 |
| 上传结果未知或回执不匹配 | 保留原任务 ID、代次和暂存字节，通过服务端 `outcome` 对账。核对 SHA、图片字节数及项目关联后确认。无法确定时保留未知状态 |
| 进程中断 | 确认旧所有者已退出、接管者能访问同一暂存，并核对服务端租约。重新启动同一来源的进程，使用原任务及回执恢复 |

## 备份与隔离恢复

1. 在工作台暂停目标来源，等待活动租约收尾。记录各站游标、代次、在途任务和回执计数，停止对应执行进程。跨主机迁移前同时关闭原主机自动启动。
2. 按 [工作台备份说明](workbench-backup-recovery.md) 备份应用账本、原图、发布资料和 Journal。外部三站的自定义暂存目录需**分别**备份。用 SQLite 在线备份接口为每个暂存库生成一致副本，同时保存该目录的暂存图片、分段文件、站点标记和校验清单。在复制期间保持这些执行器停止。
3. 在新目录解包，核对清单内文件的字节数和 SHA-256，检查 SQLite `PRAGMA quick_check`。逐项对照暂存任务和服务端账本，包括任务 ID、代次、来源、资产 SHA、字节数及来源项目。对上传中或结果未知的项保留字节和服务端状态。需要的文件缺失时应暂停恢复。
4. 把校验通过的目录作为该站的新挂载，检查权限、磁盘和共享解码锁。来源继续暂停，先观察唯一执行器能够主动连接。仅在用途范围允许时恢复采集，再用首条自然新建回执核验原图 SHA、项目关系和额度。异地灾备还需另存加密副本并做恢复演练。

## 回滚

**云端代码或配置回滚。** 先暂停受影响的来源并排空租约，保存当前暂存和服务端账本。停止当前所有者后，切回经过校验、能读当前暂存格式的镜像和配置，复用现有挂载。重新核对数据盘 UUID 和共享解码锁的设备号、inode。先待命复核，再按原开关和对应权限恢复。云端配置和工作台镜像可以分别回退。

**必须临时退回旧执行器时。** 先在工作台停领并对账，然后通过 `systemctl disable --now omni-source-agents.service` 停止当前两站的服务并关闭其开机启动。将来只回退一站时，应先把它排除在开机单元之外并验证另一个所有者。检查 Docker 重启策略与容器状态，在退回站点的云容器已停止且重启后也不会夺取任务的前提下，将**最新云端暂存**和文件清单迁回目标主机的新目录。对账通过、核实其他启动项已停用，再启动唯一所有者。保留站酷原有关闭状态。旧 Windows 快照只用来查证切换时的状态。

**工作台回滚。** 此次控制提示调整的上一版为 `omnisignal-ad-workbench:omni1k-f848ec81c225`。活动版本的私有发布目录保存回滚用 Compose、切换状态和经校验的上线前备份。沿用工作台发布流程排空运行中任务，核对 Journal、未知付费任务、配额、控制配置、新旧图片挂载及健康检查，再切回上一镜像。日常镜像回滚使用当前数据，保留下线后新增的记录和原图。
