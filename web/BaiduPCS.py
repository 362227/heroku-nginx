#!/usr/bin/env python3
# baidu-upload.py: 百度网盘开放平台 (xpan + access_token) 上传。
# 分片、并发、重名策略、速度显示与之前的 Go 版一致；不用 BDUSS。
#
# 基本用法:
#   python3 baidu-upload.py -file ./a.zip -dest /备份/ -parallel 40 -norapid
#   python3 baidu-upload.py -file '/content/gofile-dl/bd/*.*' -dest /备份/
#   python3 baidu-upload.py -file ./a.zip -dest /备份/ -v        # 详细模式: 每个分片进度/实时速度/重试情况
#   python3 baidu-upload.py -file ./a.zip -host c2,c10,d         # 指定多条线路, 每个分片随机选一条
#   python3 baidu-upload.py -file './*.zip' -dest /备份/ -e         # 上传成功后删除本地文件
#
# 文件过滤 (语法同 rclone, 先用 -n 预览再上传):
#   python3 baidu-upload.py -file './*' -exclude '*.tmp' -exclude '*.part' -n
#   python3 baidu-upload.py -file './*' -include '*.{zip,7z,img}' -min-size 10M -max-age 7d
#   python3 baidu-upload.py -file ./data/ -R -exclude 'node_modules/' -exclude '.git/**' -dest /备份/data/
#   python3 baidu-upload.py -file ./data -R -filter-from rules.txt -ignore-case -v -n
#   python3 baidu-upload.py -files-from list.txt -dest /备份/
#
#   规则按命令行出现顺序匹配, 第一条命中的生效; 有 include 规则时末尾隐含 '- **'。
#   * 不跨 /, ** 跨 /, ? 单字符, [a-z] [!a-z], {a,b}, {{正则}};
#   开头 / 锚定到根(否则任意层级匹配), 结尾 / 只匹配目录。
#   -include/-exclude/-filter/-include-from/-exclude-from/-filter-from/-files-from
#   -min-size -max-size -min-age -max-age -ignore-case -R -max-depth -exclude-if-present -n -v
#
# 默认只上传文件: 目录被跳过, 不递归。加 -R 才进入目录;
#   目录以 / 结尾 (./data/) 只传内容, 否则保留目录名 (./data -> /备份/data/...)。
# 通配符建议加引号由脚本展开; *.* 只匹配带点的文件名, 隐藏文件需 Python 3.11+ 才会被通配符命中。
# -dest 默认 /，一律当作网盘目录，自动接上本地文件名。
# 重名策略，默认 size:
#   size      同名且大小相同则跳过，大小不同则覆盖
#   skip      只要同名就跳过
#   overwrite 一律覆盖
#   rsync     与 size 相同
# 分片: <8GB 用 4MB，>=8GB 用 16MB，>=32GB 用 64MB; 单文件最多 1000 片, 超过就自动加大分片。
#
# 线路阶梯 (c10 -> c9 -> c8 ... -> c3 -> c2 -> c -> d, 到底再回 c10; 没有 c1, 对应的是 c.pcs.baidu.com 即 c):
#   1) 普通接口 (列目录/precreate/create/locateupload 等): 同一条线路连续 2 次连不上 (超时/握手失败/连接重置/DNS 失败),
#      就换到 c10.pcs.baidu.com, 再连续 2 次连不上换 c9, 然后 c8 ... 倒序往下。
#      注意: xpan 接口官方只在 pan.baidu.com, 备用线路返回的不是 JSON 接口数据时一律当作失败继续换, 不会把乱码当成功。
#   2) 分片上传: 同一个分片连续 2 次连不上 (还没发出数据就失败), 或者连续 10 次太慢 (发了数据但超过 -timeout 时限没传完),
#      就换到下一条阶梯线路 c10 -> c9 -> c8 ...; 接口报错 (errno) 说明线路是通的, 不计入这两个连续计数。
#   -switch-conn / -switch-slow / -line-top 可以改这三个数字; -apifallback=false 可关闭普通接口的阶梯切换。
#   开了 -rotatehost 时分片仍保持原来的逐次轮换。
#
# 最高网速 (网速上限):
#   真正开始上传后 -cap-after 秒 (默认 180 = 3 分钟) 内, 每秒取 "最近连续 -cap-window 秒 (默认 10) 的速度中位数", 其中最高的那个
#   就是最高网速 (瞬时尖峰不算, 只认稳定住以后的高速度)。扫 MD5 / 排队的时间不算在这 3 分钟里。
#   3 分钟之后一直在取: 每秒都看最近 10 秒的中位数, 出现更高的稳定速度就刷新, 最高网速 = 历史最高。
#   不满 3 分钟就传完的话, 用已经测到的最高值。
#   速度统计的是 "有效上传字节": 同一个分片并发重复上传时只算一份, 重复上传不会把速度虚报高。
#   最高网速只用在两处: ① 上传剩最后几个分片时对比速度, 把空出来的并发用上 (见下) ② 速度很低时自动调小并发 (见下)。
#   不再有 "总速度低于最高网速 xx% 就并发重试" 这种逻辑。
#
# 线路择优 (全局观, 默认开启): 不是 "这一轮比上一轮快就切换", 而是按分钟级的记录选又快又稳的线路:
#   1) 测试一轮 (-line-round, 默认 240 秒 ≈ 4 分钟): 并发均匀分摊到候选线路上 (c2,c10,c5,d 优先, 再按阶梯 c9 c8 ...),
#      每秒记录每条线路 "每个连接的平均速度" (= 该线路所有连接的合计速度 / 连接数, 与并发多少无关, 才能公平比较)。
#      一轮结束后按 "稳定速度 = 平均速度 - 0.5 x 标准差" (又快又稳) 排名, 优选最多 2 条线路:
#      第二名比第一名差 20% 以上只取第一名, 差在 20% 以内两条都取。
#   2) 选出后优选线路 (比如 c2) 的并发逐渐增多 (约 2 分钟涨满), 测速的分片逐渐减少, 最后只留 1-2 个 (-probes) 轮流测其他线路
#      (c10 c9 ... c2 c d), 不再占用大量并发。
#   3) 测速线路每测满一轮 (4 分钟, 太短不可靠) 就和优选线路比每个连接的稳定速度: 比最弱的优选线路好 15% 以上才晋升 (最多 2 条),
#      并发也逐渐增多。晋升后跑 -line-verify 秒 (默认 180 = 3 分钟), 如果每个连接的速度不如另一条优选线路 (差 20% 以上),
#      说明可能是对单 IP 限速 (一个分片看不出来), 这条线路进入冷却。
#   4) 两条优选线路长期差 20% 以上, 弱的退回测速线路 (不冷却); 优选线路进入冷却会自动换, 没有优选线路时重新测试一轮。
#   5) -host c2,c10,d: 只在指定的线路里择优 (只写一条就固定用它)。连续 -smart-slow-secs 秒 (默认 200) 总速度比最高网速慢
#      -slow-drop (1/3), 或所有分片连续重试总数超过 -smart-retries (默认 30; 期间有分片上传成功就从 0 重数),
#      才扩展到全部线路并重新测试一轮。
#   -nosmart / -rotatehost 时没有线路择优 (分别是固定 c2 / 指定线路随机, 与逐次轮换)。
#
# 单个分片重试 (逻辑不变): 分片失败重试时, 这一次重试同时走 -race 条线路 (默认 3 条: 当前线路 + 阶梯里的 c10 c9 c8 ...),
#   一条成功其余就取消 (取消的线路不算失败); 同一轮里每条线路只出现一次。
#
# 上传剩最后几个分片时 (对比速度腾出并发数用): 还没传完的分片数少于并发上限 (空出了并发名额, 比如并发 20 只剩 12 个) 时算最后阶段,
#   如果当前速度 (最近 10 秒中位数) 不到最高网速的 -tail-slow (默认 1/3, 即慢很多很多), 就用空出来的并发给剩下的分片追加线路:
#   空闲名额 = 并发上限 - 剩余分片数, 名额先给最慢的分片 (名额比剩余分片少也能帮到最卡的那几个), 每个分片最多 -race 条线路一起传,
#   先传完的赢, 其余取消。-tail-slices N 可以再限制 "剩余不超过 N 个才这样做" (默认 0 = 不限制)。
#   平时 (不是最后阶段) 不会这样做。
#
# 已上传大小: 只有分片上传成功才累加 (进度里的 "已上传" 和平均速度都按成功的分片算, 不按网速累加);
#   实时速度仍然按实际发出的字节算, 失败的分片已发的字节会扣掉。
#
# 线路冷却 (所有模式都生效, 含线路择优 / -rotatehost / -nosmart / -host 指定线路):
#   同一条 pcs 线路 (所有分片、所有请求合计) 连续 2 次 "完全连不上" (-cool-fails), 就冷却 1200 秒 (-cooldown, 0 关闭, 20 分钟):
#   冷却期间换线会跳过它, 线路择优也不会用它; 正在用它的分片下一次重试直接换线, 不再等连续 2 次; 只要有一次上传成功就清零计数。
#   只有 "完全连不上" 才计入冷却:
#     - 连接/握手阶段失败或超时、DNS 失败、连接被拒、分片一个字节都没发出去
#     - 分片发送中连续 -nodata-timeout 秒 (默认 6) 没有任何新数据
#   下面这些都不算, 不会冷却, 还会把这条线路的连续计数清零 (说明线路是通的), 只按原来的逻辑处理 (连续太慢 -switch-slow 次才换线):
#     - 速度低: 有速度但超过 -timeout 时限没传完
#     - 传到一半被重置/断开、响应不是 JSON、接口返回 errno
#     - 本地文件读取错误
#   并发竞速时被取消的线路 (别的线路先传完了) 不算失败, 不计入任何计数。
#   晋升验证没通过的线路 (见线路择优) 也冷却 1200 秒。
#
# 速度很低时自动调小并发: 即使 -parallel 设成 20, 最高网速很低 / 过去 10 分钟的上传速度中位数很低, 导致分片要传很久很久时, 会强制调小:
#   并发上限 = min(最高网速, 过去 10 分钟上传速度中位数) x 目标耗时 (-slice-time, 默认 120 秒) / 分片大小, 最少 -parallel-min (默认 3)。
#   并发数最小是 3, 小于 3 不支持 (-parallel 和 -parallel-min 都必须 >= 3), 再低的速度也不会把并发降到 3 以下。
#   速度低到连 3 个并发也达不到目标耗时时, 目标耗时自动调大 (最大 -slice-time-max, 默认 900 秒), 并发保持 3。
#   例: 家里网速只有 50KB/s、4MB 分片 -> 并发 3 (每片约 17KB/s, 要 250 秒, 目标自动从 120 调到 250 秒); 总速度 400KB/s -> 并发 11。
#   并发上限是所有文件合计的总并发 (-parallel x -transfers 是最大值); 已经在传的分片不会被打断, 只是不再领新分片。
#   每 10 秒评估一次, 降得快 (每次最多减半, 20 -> 10 -> 5 -> ...), 升得慢 (速度恢复后每 30 秒加 25%, 直到 -parallel 设定的最大值)。
#   保护: 降并发后 60 秒, 如果总速度跟着掉了 40% 以上 (说明是单连接限速, 不是带宽瓶颈, 并发多反而更快), 就恢复原并发, 10 分钟内不再强制调小。
#   -noautoparallel 可以关闭。
#
# 分片时限 (-timeout, 默认 60 秒) 和 "40% 概率自动调大":
#   速度很低时分片必须能等得更久, 否则永远传不完; 但如果每次尝试都等很久, 刚好分到慢线路的分片会卡很久很久才换线路
#   (尤其是指定了 -host, 刚开始上传很慢, 要等全部超时才恢复), 所以每次分片尝试 (包括每一轮重试换线路) 都重新掷一次:
#     - 40% (-ext-prob) 概率 "时限自动调大": 时限 = max(-timeout, 分片大小 / 每片速度 x 3 + 10 秒), 每片速度 = 参考总速度 / 正在上传的分片数。
#       参考总速度随机取 (应对网络波动): 最高网速的 2/3, 或过去 5 分钟里 "连续 10 秒中位数" 的最高值。例: 参考 400KB/s、20 个分片 -> 每片 20KB/s,
#       4MB 分片的时限约 640 秒。刚开始上传两个都还没有时用最近 60 秒的中位数, 都没有就按没调大处理。
#       无数据判定 (-nodata-timeout) 也同理: 速度低时至少等 3 x (32KB 发完所需时间), 否则低速下会被当成 "没有数据" 误杀。
#     - 60% 概率不调大: 还是以前的逻辑, 到 -timeout (和 -nodata-timeout) 就换线路重试。
#   每一轮重试换线路都会重新比较 (无限次), 速度正常时自动调大算出来的时限不比 -timeout 长, 等于没调大。
#   保证: 所有正在上传的分片 (>= 2 个) 不会同时都在自动调大下上传。如果正好都是, 就把上传进度最小的分片立刻换线路重试 (这一次不自动调大)。
#   只剩 1 个分片时不强制, 否则网速真的很低时永远传不完。
#   立刻换到更快的线路: 自动调大且正在上传的分片, 每秒按 "剩余时间 vs 换到当前更快的线路 (比如 c2, 看每个连接的速度) 重新传需要的时间"
#   比较, 重新传所需时间不到继续传完所需时间的 60%, 就立刻取消换过去重试 (不算失败, 这一次也不自动调大), 并同时把并发上限调大回设定的最大值
#   (5 分钟内不再因为速度低强制调小)。同一个分片两次立刻换线路至少隔 30 秒; 这个比较需要线路择优 (没有 -nosmart / -rotatehost)。
#   速度过低时没有硬上限 (-timeout-max 默认 0 = 不限; 设了也不会低于 -timeout), -timeout-factor 可改倍数。
#   连接/握手阶段的超时和 socket 超时也用同样的值 (没调大的就是原来的)。
#
# 零速度快速判定 (-nodata-timeout, 默认 6 秒, 速度低时自动调大):
#   分片还没发完时, 连续 6 秒没有任何新数据 (包括连接/握手阶段一个字节都没发出去) 就立刻中断本次尝试, 不再等 -timeout 的整体时限。
#   这种情况按 '连不上' 算, 连续 2 次就换线 (c10 -> c9 -> ...), 同时计入线路冷却。-timeout 仍然是单次尝试的总时限 (慢但有速度的分片用它, 不冷却)。
#
# 网络容错: 普通接口遇到网络错误会自动重试 NET_RETRY 次 (同线路间隔 3/6/9... 秒, 最长 30 秒, 换线路时等 1 秒)。
#   分片上传自己有 SLICE_RETRY 次重试 (间隔 2/4/6... 秒, 最长 10 秒)。
#
# -v 详细模式会额外打印:
#   - 每个分片的开始/完成 (大小、用时、速度、线路), 失败原因与重试 (第几次、连不上/太慢的连续次数、换到哪条线路、等待多久)
#   - 并发竞速: 哪几条线路同时传这个分片、谁先传完、追加了哪条线路
#   - 每 3 秒列出所有正在上传的分片: 实时速度、重试次数、本次用时 (等待重试的分片也会列出)
#   - 每 20 秒一行文件总进度: 百分比、实时速度、平均速度、活跃分片数、已完成分片数、重试数、总用时、ETA
#   - 文件大小/分片数、存在性检查、precreate、create、校验等各步骤信息
#   - 被排除的文件及原因 / 被包含的文件

import argparse
import collections
import glob
import hashlib
import http.client
import json
import os
import posixpath
import random
import re
import socket
import ssl
import statistics
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

KB = 1 << 10
MB = 1 << 20
GB = 1 << 30

MIN_BLOCK = 4 * MB
MID_BLOCK = 16 * MB
MAX_BLOCK = 64 * MB
MID_THRESHOLD = 8 * GB
MAX_THRESHOLD = 32 * GB
RECOMMENDED = 32 * GB
MAX_SIZE = 128 * GB
SLICE_MD5 = 256 * KB
EMPTY_MD5 = "d41d8cd98f00b204e9800998ecf8427e"

SKIP, OVERWRITE, RSYNC, SIZE = "skip", "overwrite", "rsync", "size"
UA = "pan.baidu.com"
FIXED_HOST = "https://c2.pcs.baidu.com"
SLICE_RETRY = 30  # 单个分片最多尝试次数 (要够走完 "连续 10 次太慢" 再换线路的阶梯)
NET_RETRY = 12  # 普通接口 (非分片) 遇到网络错误时的最大尝试次数 (每条线路 2 次, 够走 6 条线路)
CONN_SWITCH = 2  # 连续这么多次连不上就换线路
SLOW_SWITCH = 10  # 分片连续这么多次太慢就换线路
LADDER_TOP = 10  # 阶梯起点: c10 -> c9 -> ... -> c2 -> c -> d (没有 c1)
COOL_FAILS = 2  # 同一条线路 (所有分片合计) 连续这么多次完全连不上, 就进入冷却 (冷却时长 HOST_COOLDOWN)
NODATA_TIMEOUT = 6  # 分片发送中连续这么多秒没有任何新数据 (含一个字节都没发出去) 就立刻中断, 不等整体时限
MAX_SLICES = 1000  # 单个文件最多切成多少个分片
DEFAULT_PREFER = "c2,c10,c5,d"  # 智能择优: 优先测试的线路
HOST_COOLDOWN = 1200  # 线路连续完全连不上后冷却秒数 (20 分钟)
SPEED_WINDOW = 4.0  # 实时速度的滑动窗口秒数
CAP_AFTER = 180  # 真正上传满这么多秒 (3 分钟) 时定出最高网速 (连续 CAP_WINDOW 秒中位数的最高值), 之后每秒继续取, 更高就刷新
CAP_WINDOW = 10  # 网速上限取 "连续多少秒的中位数" 的最高值 (瞬时尖峰不算)
SLOW_DROP = 1.0 / 3  # 总速度比网速上限慢这么多 (1/3) 就算偏低
SMART_SLOW_SECS = 200  # 连续这么多秒偏低 -> 启用智能择优
SMART_RETRIES = 30  # 所有分片连续重试总数超过这个数 -> 启用智能择优
RACE_WIDTH = 3  # 同一个分片最多同时走几条线路 (重试 / 总速度偏低时的并发重试 / 并发测速)
PAR_MIN = 3  # 并发数最小 3, 小于 3 不支持 (自动调小并发时也不会低于它)
PAR_SLICE_TIME_MAX = 900  # 速度太低时目标耗时会自动调大, 最大到这么多秒
PAR_SLICE_TIME = 120  # 目标: 每个分片 120 秒内传完; 速度低到超过这个时间, 就强制调小并发
PAR_WINDOW = 600  # 看过去多少秒 (10 分钟) 的上传速度中位数来决定并发
TIMEOUT_FACTOR = 3.0  # 速度低时, 分片时限 = 分片大小 / 每片速度 x 这个倍数 + TIMEOUT_EXTRA (-timeout 只是最低值)
TIMEOUT_EXTRA = 10  # 分片时限额外加的秒数 (握手 / 服务器处理)
NODATA_CHUNK = 32 * KB  # 速度低时, 无数据判定至少要等 3 x (这么大的一块数据发完所需时间)
LINE_ROUND = 240  # 线路测试一轮的时间 (约 4 分钟); 测速线路每测满一轮才和优选线路比较
LINE_VERIFY = 180  # 测速线路晋升为优选后, 并发增多跑多久 (3 分钟) 再验证
LINE_RAMP = 120  # 优选线路并发涨满用多久
MIN_LINE_SAMPLES = 30  # 一条线路至少要有这么多秒的速度记录才有资格参与排名
LINE_TOL = 0.20  # 第二名比第一名差在 20% 以内才一起取; 验证时比优选线路差 20% 以上就冷却
PROMOTE_MARGIN = 1.15  # 测速线路要比最弱的优选线路好 15% 以上才晋升
MAX_MAINS = 2  # 最多优选 2 条线路
POOL_MAX = 24  # 测速候选线路上限
TAIL_SLICES = 0  # 0 = 自动: 只要还没传完的分片数少于并发上限 (空出了并发名额) 就算 "最后几个分片"; 设数字则再限制不超过这么多
TAIL_SLOW = 1.0 / 3  # 末尾时当前速度低于最高网速的这个比例, 才算 "慢很多很多"
HEDGE_AFTER = 5  # 总速度偏低时, 一个分片传了多少秒还没传完 (且比应有速度慢) 才追加并发线路
EXT_PROB = 0.4  # 每次分片尝试有这么大概率 "时限自动调大", 其余 (60%) 仍按 -timeout 到点就换线路重试 (以前的逻辑)
REROUTE_MIN_AGE = 15  # 调大时限的分片这一轮至少跑了这么多秒, 才会比较要不要立刻换到更快的线路
REROUTE_GAIN = 0.6  # 换到更快线路重新传所需时间 < 继续传完所需时间的这个比例, 才立刻换
REROUTE_COOLDOWN = 30  # 同一个分片两次立刻换线路之间至少隔这么多秒
MAX_REROLL = 40  # 同一轮里最多连续立刻换线路这么多次
QUIET = False  # 多文件并发时关闭每个文件各自的 \r 进度行
VERBOSE = False  # -v: 详细输出
PRINT_LOCK = threading.Lock()


EXPIRED_CODES = (-6, 110, 111, 20016)  # token 无效/过期 (20016: nas access token expired)


class TokenExpired(RuntimeError):
    pass


class LocalFileError(Exception):
    """本地文件打不开/读不全。跟线路无关: 不计入换线计数, 也不计入线路冷却。"""


def log(fid, msg):
    """带时间戳的整行日志, 多线程下不会串行。"""
    ts = time.strftime("%H:%M:%S")
    with PRINT_LOCK:
        print("%s [%s] %s" % (ts, fid, msg))
        sys.stdout.flush()


def log_lines(fid, msgs):
    """一次锁住多行, 避免同一文件的分片进度被别的线程插开。"""
    if not msgs:
        return
    ts = time.strftime("%H:%M:%S")
    with PRINT_LOCK:
        for msg in msgs:
            print("%s [%s] %s" % (ts, fid, msg))
        sys.stdout.flush()


def vlog(fid, msg):
    if VERBOSE:
        log(fid, msg)


class Meter:
    """字节计数 + 滑动窗口实时速度。add() 可传负数 (分片失败时回滚已计字节)。"""

    def __init__(self, window=SPEED_WINDOW):
        self.lock = threading.Lock()
        self.total = 0
        self.window = window
        self.samples = collections.deque([(time.time(), 0)])

    def add(self, n):
        with self.lock:
            self.total += n

    def rate(self):
        """采样一次并返回窗口内平均速度 (B/s); 建议每秒调用一次。"""
        now = time.time()
        with self.lock:
            self.samples.append((now, self.total))
            while len(self.samples) > 2 and self.samples[1][0] <= now - self.window:
                self.samples.popleft()
            t0, b0 = self.samples[0]
            dt = now - t0
            if dt < 0.3:
                return 0.0
            return max(0.0, (self.total - b0) / dt)


class Counter:
    def __init__(self):
        self.lock = threading.Lock()
        self.n = 0

    def add(self, d):
        with self.lock:
            self.n = max(0, self.n + d)

    def get(self):
        with self.lock:
            return self.n


G_METER = Meter()  # 所有文件的全局有效已发送字节 (同一分片并发重复上传的只算一份)
G_ACTIVE = Counter()  # 当前正在上传的分片数 (所有文件合计)
G_REMAIN = Counter()  # 还没上传成功的分片数 (所有已开始上传的文件合计), 用来判断是不是只剩最后几个分片
G_DONE = Counter()  # 已经上传成功的字节 (按分片上传成功才累加, 不按网速累加)


def norm_host(h):
    h = (h or "").strip()
    if not h:
        return ""
    if "://" not in h:
        if "." not in h:
            h = "%s.pcs.baidu.com" % h  # c2 -> c2.pcs.baidu.com
        h = "https://" + h
    u = urllib.parse.urlparse(h)
    if not u.hostname:
        return ""
    return "%s://%s" % ("https" if u.scheme == "http" else (u.scheme or "https"), u.hostname)


def short_host(h):
    n = urllib.parse.urlparse(h).hostname or h
    return n[:-len(".pcs.baidu.com")] if n.endswith(".pcs.baidu.com") else n


def mean(xs):
    xs = list(xs)
    return sum(xs) / len(xs) if xs else 0.0


def ladder_list(top):
    """阶梯: c<top> -> c<top-1> -> ... -> c2 -> c -> d (没有 c1, 对应的是 c.pcs.baidu.com 即 c, 最后是 d)。"""
    top = max(1, int(top))
    return ["https://c%d.pcs.baidu.com" % k for k in range(top, 1, -1)] + [
        "https://c.pcs.baidu.com", "https://d.pcs.baidu.com"]


def ladder_pick(k, top, avoid=()):
    """倒序阶梯: k=0 -> c<top>, k=1 -> c<top-1> ... c2 -> c -> d, 到底后回到 c<top>。
    跳过 avoid 里的线路。返回 (线路, 新的 k)。"""
    lst = ladder_list(top)
    n = len(lst)
    for j in range(n):
        h = lst[(k + j) % n]
        if h not in avoid:
            return h, k + j + 1
    return lst[k % n], k + 1  # 全被 avoid 了: 硬着头皮按顺序来


def ladder_take(lad, top, count, avoid=()):
    """从阶梯里连续取 count 条互不相同、不在 avoid 里的线路 (c10 -> c9 -> c8 ...), 并推进阶梯位置 lad["k"]。"""
    out, av = [], set(avoid)
    for _ in range(max(0, count)):
        h, lad["k"] = ladder_pick(lad["k"], top, av)
        if h in av:
            break
        out.append(h)
        av.add(h)
    return out


def looks_like_api(body):
    """备用线路返回的内容必须是 JSON 对象, 否则当作这条线路不可用。"""
    try:
        return isinstance(json.loads(body), dict)
    except Exception:
        return False


class HostHealth:
    """全局线路冷却, 所有分片/所有请求共用, 与是否开智能择优无关。
    只统计 "完全连不上" (连接/握手失败、一个字节都没发出去、-nodata-timeout 秒无任何新数据):
    同一条 pcs 线路连续 fails 次 -> 冷却 cooldown 秒 (cooldown<=0 关闭)。
    速度慢、传到一半断开、接口报错等失败不调用 fail(), 只调用 ok(host, False) 清零连续计数, 不会冷却。
    冷却中的线路: 阶梯/轮换换线时被跳过, 正在使用它的分片下一次重试直接换走。"""

    def __init__(self, cooldown=HOST_COOLDOWN, fails=COOL_FAILS):
        self.lock = threading.Lock()
        self.cooldown = float(cooldown or 0)
        self.fails = max(1, int(fails))
        self.st = {}
        self.on_cool = None  # 进入冷却时回调 (通知智能择优换主线路)

    @staticmethod
    def _key(host):
        h = norm_host(host)
        return h if h.endswith(".pcs.baidu.com") else ""  # 只管上传线路, 不管 pan.baidu.com / openapi

    def fail(self, host):
        """记一次 '完全连不上'。返回 True 表示这一次让线路刚好进入冷却。"""
        k = self._key(host)
        if not k or self.cooldown <= 0:
            return False
        now = time.time()
        with self.lock:
            e = self.st.setdefault(k, {"cons": 0, "dead": 0.0})
            if e["dead"] > now:
                return False  # 已经在冷却, 别的分片的在途失败不重复触发
            e["cons"] += 1
            if e["cons"] < self.fails:
                return False
            e["cons"] = 0
            e["dead"] = now + self.cooldown
        log("cool", "线路 %s 连续 %d 次完全连不上, 冷却 %d 秒 (期间不再使用)" % (short_host(k), self.fails, int(self.cooldown)))
        cb = self.on_cool
        if cb:
            try:
                cb(k)
            except Exception:
                pass
        return True

    def cool(self, host, secs=None):
        """直接让一条线路进入冷却 (不看连续失败计数), 比如晋升验证没通过的线路。"""
        k = self._key(host)
        if not k or self.cooldown <= 0:
            return False
        with self.lock:
            e = self.st.setdefault(k, {"cons": 0, "dead": 0.0})
            e["cons"] = 0
            e["dead"] = time.time() + (secs or self.cooldown)
        return True

    def ok(self, host, clear=True):
        """线路是通的。clear=True (真正上传成功) 连冷却一起清掉; False (连上了但慢/断开/接口报错) 只清连续计数。"""
        k = self._key(host)
        if not k:
            return
        with self.lock:
            e = self.st.get(k)
            if e:
                e["cons"] = 0
                if clear:
                    e["dead"] = 0.0

    def is_dead(self, host):
        k = self._key(host)
        if not k:
            return False
        with self.lock:
            e = self.st.get(k)
            return bool(e and e["dead"] > time.time())

    def dead_set(self):
        now = time.time()
        with self.lock:
            return {h for h, e in self.st.items() if e["dead"] > now}


class NetMonitor:
    """最高网速 (网速上限) 探测 + 总速度偏低判定。每秒采样一次全局有效上传速度 (G_METER, 重复并发上传的字节只算一份)。
    - 每秒算 "最近 window 秒的速度中位数" (瞬时尖峰不会拉高它)。真正在上传满 after 秒 (默认 3 分钟, 扫 MD5 / 排队的时间不算)
      时, 把这段时间里中位数的最高值定为网速上限 cap; 之后每秒继续取, 出现更高的稳定速度 (中位数) 就刷新, cap = 历史最高。
      (不满 3 分钟就传完时, best() 返回已经测到的最高值。)
    - cap 只用在: ① 上传剩最后几个分片时对比速度, 空出来的并发给剩下的分片 ② 速度很低时自动调小并发 ③ 指定 -host 时,
      连续 slow_secs 秒比 cap 慢 drop 就扩展到全部线路 (on_long_slow)。
    只有真的有分片在上传 (active>0) 才判偏低, 没分片在传 (扫 MD5 / 校验 / 排队) 既不算偏低也不打断连续计数。"""

    def __init__(self, meter, after=CAP_AFTER, window=CAP_WINDOW, drop=SLOW_DROP, slow_secs=SMART_SLOW_SECS):
        self.lock = threading.Lock()
        self.meter = meter
        self.window = max(3, int(window))
        self.after = max(float(after), float(self.window) * 2)
        self.drop = min(0.95, max(0.05, float(drop)))
        self.slow_secs = max(1, int(slow_secs))
        self.cap = 0.0  # 定下来的网速上限, 0 = 还没定
        self.armed = False
        self.warm_best = 0.0  # 上传满 after 秒之前观察到的最高稳定中位数
        self.logged_cap = 0.0  # 上次打印的最高网速 (之后刷新时限制打印频率)
        self.logged_t = 0.0
        self.active_secs = 0.0  # 真正在上传的累计秒数
        self.act_samples = collections.deque()  # 有分片在上传的那些秒的 (时间, 速度), 用来估计当前总速度
        self.act_keep = PAR_WINDOW + 60  # 保留多少秒
        self.samples = collections.deque()  # (时间, 当秒速度)
        self.med_hist = collections.deque()  # 有分片在上传时每秒的 (时间, 最近 window 秒中位数), 用来取过去 5 分钟的最高中位数
        now = time.time()
        self.t_start = now
        self.last_t = now
        self.last_total = meter.total
        self.med = 0.0
        self.slow_now = False
        self.slow_streak = 0
        self.fired = False
        self.on_long_slow = None

    def is_slow(self):
        return self.slow_now and self.cap > 0

    def best(self):
        """最高网速: 已经定下来的网速上限; 还没定 (上传不满 3 分钟) 时用目前测到的最高稳定速度。"""
        return self.cap if self.armed else self.warm_best

    def ref_speed(self):
        """当前总速度估计 (B/s): 最近 60 秒里有分片在上传的那些秒的中位数。样本不足 5 个或中位数为 0 时返回 0 (未知)。
        用来按速度自动调大分片时限, 用中位数是为了不被瞬时尖峰拉高 (拉高会让时限偏短)。"""
        now = time.time()
        with self.lock:
            vals = [sp for t, sp in self.act_samples if t > now - 60]
        if len(vals) < 5:
            return 0.0
        return statistics.median(vals)

    def peak5(self, now=None):
        """过去 5 分钟里 "连续 window 秒速度中位数" 的最高值 (稳定的高速度, 不是瞬时尖峰); 没有数据返回 0。"""
        now = now or time.time()
        with self.lock:
            vals = [m for t, m in self.med_hist if t > now - 300]
        return max(vals) if vals else 0.0

    def med_speed(self, window, now=None):
        """最近 window 秒里有分片在上传的那些秒的速度中位数。返回 (中位数, 样本数)。"""
        now = now or time.time()
        with self.lock:
            vals = [sp for t, sp in self.act_samples if t > now - window]
        if not vals:
            return 0.0, 0
        return statistics.median(vals), len(vals)

    def threshold(self):
        return self.cap * (1.0 - self.drop)

    def tick(self, now, active):
        """每秒调用一次。"""
        total = self.meter.total
        dt = max(now - self.last_t, 0.2)
        speed = max(0.0, (total - self.last_total) / dt)  # 回滚造成的负增量当 0
        self.last_t, self.last_total = now, total
        msgs = []
        fire = None
        with self.lock:
            self.samples.append((now, speed))
            while self.samples and self.samples[0][0] < now - self.window - 2:
                self.samples.popleft()
            if active > 0:
                self.act_samples.append((now, speed))
                self.active_secs += dt
            while self.act_samples and self.act_samples[0][0] < now - self.act_keep:
                self.act_samples.popleft()
            recent = [s for t, s in self.samples if t > now - self.window]
            med = statistics.median(recent) if len(recent) >= max(3, int(self.window * 0.8)) else None
            self.med = med or 0.0
            if active > 0 and med is not None:
                self.med_hist.append((now, med))
            while self.med_hist and self.med_hist[0][0] < now - 300:
                self.med_hist.popleft()

            if not self.armed:
                if med is not None and active > 0 and med > self.warm_best:
                    self.warm_best = med
                if self.active_secs >= self.after and self.warm_best > 0:
                    self.armed = True
                    self.cap = self.warm_best
                    self.logged_cap, self.logged_t = self.cap, now
                    msgs.append("最高网速已测出 (开始上传 %s 内, 连续 %ds 速度中位数的最高值): %s/s, 之后继续每秒取, 出现更高的稳定速度就刷新" % (
                        fmt_elapsed(self.active_secs), self.window, convert_size(self.cap, 2)))

            elif active > 0 and med is not None and med > self.cap:
                self.cap = med  # 之后一直取: 出现更高的稳定速度 (连续 window 秒的中位数) 就刷新

            # 打印限频: 比上次打印的高 10% 以上并且隔了 10 秒才打印 (每秒检查, 不会漏掉最后一次刷新)
            if self.armed and self.cap >= self.logged_cap * 1.1 and now - self.logged_t >= 10:
                self.logged_cap, self.logged_t = self.cap, now
                msgs.append("最高网速刷新: 连续 %ds 速度中位数的历史最高 %s/s (已上传 %s)" % (
                    self.window, convert_size(self.cap, 2), fmt_elapsed(self.active_secs)))

            if self.armed and self.cap > 0 and active > 0 and med is not None:
                thr = self.threshold()
                if self.slow_now:
                    if med >= thr * 1.1:  # 回差, 避免在阈值附近来回抖动
                        self.slow_now = False
                elif med < thr:
                    self.slow_now = True
                if med < thr:
                    self.slow_streak += 1
                else:
                    self.slow_streak = 0
                if not self.fired and self.slow_streak >= self.slow_secs:
                    self.fired = True
                    fire = "连续 %d 秒总速度 %s/s 比最高网速 %s/s 慢 %d%% 以上" % (
                        self.slow_streak, convert_size(med, 2), convert_size(self.cap, 2), int(round(self.drop * 100)))
            elif active == 0:
                self.slow_now = False
        for m in msgs:
            log("cap", m)
        if fire and self.on_long_slow:
            try:
                self.on_long_slow(fire)
            except Exception as e:
                log("cap", "触发扩展线路失败: %s" % e)

    def summary(self):
        with self.lock:
            if self.armed:
                return "最高网速 %s/s (上传满 %d 秒后一直在刷新, 取历史最高)" % (convert_size(self.cap, 2), int(self.after))
            if self.warm_best > 0:
                return "上传不满 %d 秒, 目前测到的最高网速 %s/s" % (int(self.after), convert_size(self.warm_best, 2))
            return "未测到最高网速 (上传时间不足或没有稳定上传)"


class Gate:
    """总并发闸门: 每个分片开始前先拿一个名额, 名额数 (limit) 可以随时调小/调大。
    调小时已经在传的分片不受影响, 只是新分片要排队等名额。"""

    def __init__(self, limit):
        self.cv = threading.Condition()
        self.limit = max(1, int(limit))
        self.max = self.limit
        self.active = 0

    def acquire(self, stop=None):
        with self.cv:
            while self.active >= self.limit:
                if stop is not None and stop.is_set():
                    return False
                self.cv.wait(1.0)
            self.active += 1
            return True

    def release(self):
        with self.cv:
            self.active = max(0, self.active - 1)
            self.cv.notify_all()

    def set_limit(self, n):
        with self.cv:
            self.limit = max(1, min(self.max, int(n)))
            self.cv.notify_all()


class ParallelGovernor:
    """速度很低时强制调小并发 (即使 -parallel 设得很大), 速度恢复后逐步加回, 上限是设定的最大并发。
    依据: S = min(网速上限, 过去 window 秒 (10 分钟) 上传速度中位数); 并发上限 = S x target / 分片大小。
    也就是让每个分片在 target 秒 (默认 120) 内能传完; 速度低到并发多了每片要传很久很久, 就把并发降下来。
    每 10 秒评估一次: 降得快 (每次最多减半), 升得慢 (每 30 秒最多加 25%)。
    保护: 降并发后 60 秒总速度掉了 40% 以上 -> 不是带宽瓶颈 (单连接限速), 恢复原并发并 10 分钟内不再强制调小。"""
    EVAL_EVERY = 10

    def __init__(self, client, gate, min_limit=PAR_MIN, target=PAR_SLICE_TIME, window=PAR_WINDOW, enabled=True,
                 target_max=PAR_SLICE_TIME_MAX):
        self.c = client
        self.gate = gate
        self.min_limit = max(min(PAR_MIN, gate.max), min(int(min_limit), gate.max))
        self.target = max(1.0, float(target))
        self.target_max = max(self.target, float(target_max))  # 速度太低时目标耗时最大调到这么多秒
        self.window = max(60.0, float(window))
        self.enabled = bool(enabled)
        self.last_eval = 0.0
        self.last_change = 0.0
        self.hold_until = 0.0
        self.pending = None

    def boost(self, now=None):
        """发现更快的线路时调大并发上限 (恢复到设定的最大值), 5 分钟内不再因为速度低强制调小。"""
        if not self.enabled:
            return
        now = now or time.time()
        gate = self.gate
        if gate.limit >= gate.max:
            return
        old = gate.limit
        gate.set_limit(gate.max)
        self.pending = None
        self.hold_until = now + 300
        self.last_change = now
        log("parallel", "发现更快的线路, 并发上限 %d -> %d (设定最大 %d), 5 分钟内不再强制调小" % (old, gate.max, gate.max))

    def plan(self, s, n):
        """速度 s (B/s)、分片大小 n 下的并发上限。返回 (并发数, 实际目标秒数)。
        正常: 并发 = s x target / n, 最少 min_limit (3, 小于 3 不支持)。
        速度太低, 连 min_limit 个并发也达不到目标耗时: 目标耗时自动调大 (最大 target_max), 并发保持 min_limit。"""
        s = max(s, 1e-3)
        t = self.target
        lo = self.min_limit
        if s * t / n < lo:
            t = max(t, min(self.target_max, n * lo / s))
        k = int(s * t / n)
        return max(lo, min(self.gate.max, k)), t

    def tick(self, now=None):
        if not self.enabled:
            return
        now = now or time.time()
        if now - self.last_eval < self.EVAL_EVERY:
            return
        self.last_eval = now
        c, nm, gate = self.c, self.c.netmon, self.gate
        n = c.cur_block
        if not n or G_ACTIVE.get() == 0:
            return
        limit = gate.limit

        # 上一轮降并发有没有用: 总速度跟着掉了很多 -> 单连接限速, 并发多反而更快, 恢复
        if self.pending and now - self.pending["t"] >= 60:
            p, self.pending = self.pending, None
            s1, cnt = nm.med_speed(40, now)
            if cnt >= 20 and p["s0"] > 0 and s1 < 0.6 * p["s0"] and limit < p["k0"]:
                gate.set_limit(p["k0"])
                self.hold_until = now + 600
                self.last_change = now
                log("parallel", "降并发后总速度从 %s/s 掉到 %s/s (不是带宽瓶颈, 可能是单连接限速), 并发恢复到 %d, 10 分钟内不再强制调小" % (
                    convert_size(p["s0"], 2), convert_size(s1, 2), p["k0"]))
                return

        med, cnt = nm.med_speed(self.window, now)
        if cnt < 30 or med <= 0:
            return  # 样本不够 (或完全没速度), 先不动
        cap = nm.cap
        s_down = min(cap, med) if cap > 0 else med
        k_down, t_eff = self.plan(s_down, n)

        if k_down < limit:  # 速度很低: 并发太多, 每片要传很久很久
            if now < self.hold_until:
                return
            new = max(k_down, limit // 2, self.min_limit)  # 每次最多减半
            if new < limit:
                if self.pending is None:
                    s0, _ = nm.med_speed(30, now)
                    self.pending = {"t": now, "k0": limit, "s0": s0}
                gate.set_limit(new)
                self.last_change = now
                per = s_down / max(1, limit)
                log("parallel", "速度很低: 过去 %d 秒上传速度中位数 %s/s%s, %s 分片在 %d 并发下每片约 %s/s, 要 %s 才传完 (目标 ≤ %ds%s), 强制调小并发上限 %d -> %d (设定最大 %d)" % (
                    int(min(self.window, cnt)), convert_size(med, 2),
                    (" (网速上限 %s/s)" % convert_size(cap, 2)) if cap > 0 else "",
                    convert_size(n, 2), limit, convert_size(per, 2), fmt_elapsed(n / max(per, 1e-3)),
                    int(t_eff), "; 速度太低, 目标已自动从 %d 秒调大" % int(self.target) if t_eff > self.target else "",
                    limit, new, gate.max))
            return

        # 速度恢复: 慢慢加回, 要求最近 2 分钟的速度也撑得住
        med2, cnt2 = nm.med_speed(120, now)
        s_up = min(cap, med2) if cap > 0 else med2
        k_up = min(k_down, self.plan(s_up, n)[0])
        if limit < gate.max and cnt2 >= 30 and k_up > limit and (k_up >= limit * 1.2 or k_up >= gate.max) \
                and now - self.last_change >= 30:
            new = min(gate.max, k_up, limit + max(1, limit // 4))
            if new > limit:
                gate.set_limit(new)
                self.last_change = now
                log("parallel", "速度恢复 (过去 %d 秒中位数 %s/s), 并发上限 %d -> %d (设定最大 %d)" % (
                    int(min(self.window, cnt)), convert_size(med, 2), limit, new, gate.max))


class LineManager:
    """线路择优 (全局观)。不再是 "这一轮比上一轮快就切换", 而是按分钟级的速度记录选出又快又稳的线路:
    1) 测试一轮 (round_secs, 默认 240 秒): 并发均匀分摊到候选线路上, 每秒记录每条线路 "每个连接的平均速度"
       (= 该线路所有连接的合计速度 / 连接数, 与并发多少无关, 才能公平比较)。
       一轮结束后按 "稳定速度 = 平均速度 - 0.5 x 标准差" (又快又稳) 排名, 优选最多 2 条线路:
       第二名比第一名差 20% 以上只取第一名, 差在 20% 以内两条都取。
    2) 选出后优选线路的并发逐渐增多 (ramp_secs), 测速的分片逐渐减少到只留 1-2 个 (-probes), 轮流测其他线路 (c10 c9 ... c2 c d)。
    3) 测速线路每测满一轮 (4 分钟, 太短不可靠) 就和优选线路比每个连接的稳定速度: 比较弱的优选线路好 15% 以上就晋升,
       并发也逐渐增多; 晋升后跑 verify_secs (默认 3 分钟), 如果每个连接的速度不如另一条优选线路 (差 20% 以上), 说明是
       对单 IP 限速 (一个分片看不出来), 这条线路进入冷却。
    4) 优选线路挂了 (连续 2 次完全连不上进入冷却) 会自动换, 没有优选线路时重新测试一轮。
    线路速度统计只看线路本身 (每秒记录), 不依赖分片是否传完; 已上传大小另外按分片上传成功才累加。"""

    def __init__(self, client, user_lines=(), prefer=(), probes=0, round_secs=LINE_ROUND, verify_secs=LINE_VERIFY,
                 ramp_secs=LINE_RAMP, min_samples=MIN_LINE_SAMPLES, ladder_top=LADDER_TOP):
        self.c = client
        self.lock = threading.RLock()
        self.round_secs = float(round_secs)
        self.verify_secs = float(verify_secs)
        self.ramp_secs = float(ramp_secs)
        self.min_samples = max(3, int(min_samples))
        self.probes_fixed = int(probes or 0)
        self.ladder = ladder_list(ladder_top)
        seen = []
        for x in prefer:
            h = norm_host(x)
            if h and h not in seen:
                seen.append(h)
        self.prefer = seen
        self.user_lines = [h for h in user_lines]
        self.restricted = bool(self.user_lines)
        self.extra = []  # locateupload 返回的线路, 只当测速候选
        self.series = {}  # 线路 -> deque[(时间, 合计速度, 每连接速度, 连接数)]
        self.bytes, self.last_bytes = {}, {}
        self.act = {}  # 正在发送的连接数
        self.live = {}  # 分配给这条线路的分片数 (按分配时算)
        self.expo = {}  # 累计被测试的秒数
        self.last_probe = {}  # 上次测速结束的时间, 用来轮流
        self.mains = []
        self.probe_lines = []
        self.targets = {}
        self.cands, self.pool = [], []
        self.phase = "survey"
        now = time.time()
        self.t_survey = now
        self.t_sel = 0.0
        self.last_t = now
        self.last_check = now
        self._setup()

    # ---------- 候选线路 ----------

    def _setup(self):
        if self.restricted:
            self.cands = list(self.user_lines)
            self.pool = list(self.user_lines)
        else:
            order = self.prefer + [h for h in self.ladder if h not in self.prefer]
            n = max(4, min(len(order), self.c.total_conc // 2))
            self.cands = order[:n]
            self.pool = self.ladder + [h for h in self.prefer if h not in self.ladder]
            for h in self.extra:
                if h not in self.pool and len(self.pool) < POOL_MAX:
                    self.pool.append(h)
        if len(self.cands) == 1:  # 只指定了一条线路: 不用测, 固定用它
            self.mains = [self._entry(self.cands[0], time.time(), True)]
            self.phase = "steady"
            self.t_sel = time.time()

    def _entry(self, host, now, confirmed):
        return {"host": host, "t0": now, "base": max(1, self.live.get(host, 0)),
                "verify_until": None if confirmed else now + self.verify_secs, "confirmed": confirmed}

    def add_hosts(self, hosts):
        """locateupload 返回的线路加入测速候选 (只在没限定线路时)。"""
        with self.lock:
            for h in hosts or []:
                h = norm_host(h)
                if h and h not in self.extra:
                    self.extra.append(h)
                if h and not self.restricted and h not in self.pool and len(self.pool) < POOL_MAX:
                    self.pool.append(h)

    def expand(self, reason):
        """指定了 -host 时, 连续太慢/连续重试太多: 扩展到全部线路, 重新测试一轮。"""
        with self.lock:
            if not self.restricted:
                return False
            self.restricted = False
            now = time.time()
            self._setup()
            self.phase = "survey"
            self.t_survey = now
            self.mains, self.probe_lines, self.targets = [], [], {}
            self.expo = {}
            self._log("扩展到全部线路并重新测试一轮: %s" % reason)
            return True

    @staticmethod
    def _log(msg):
        log("line", msg)

    # ---------- 数据采集 ----------

    def enter(self, host):
        with self.lock:
            self.act[host] = self.act.get(host, 0) + 1

    def leave(self, host):
        with self.lock:
            self.act[host] = max(0, self.act.get(host, 0) - 1)

    def add_bytes(self, host, k):
        if k > 0:
            with self.lock:
                self.bytes[host] = self.bytes.get(host, 0) + k

    def unassign(self, host):
        with self.lock:
            self.live[host] = max(0, self.live.get(host, 0) - 1)

    def stat(self, host, since=None, window=None, now=None):
        """线路的稳定速度统计: (稳定速度, 平均速度, 标准差, 样本秒数) 或 None (数据不够)。
        每秒一个样本 = 这一秒该线路每个连接的平均速度; 稳定速度 = 平均 - 0.5 x 标准差 (又快又稳)。"""
        dq = self.series.get(host)
        if not dq:
            return None
        now = now or time.time()
        vals = [per for (t, tot, per, a) in dq
                if (since is None or t >= since) and (window is None or t > now - window)]
        if len(vals) < self.min_samples:
            return None
        m = sum(vals) / len(vals)
        sd = statistics.pstdev(vals)
        return max(0.0, m - 0.5 * sd), m, sd, len(vals)

    def _is_main(self, host):
        return any(m["host"] == host for m in self.mains)

    def main_hosts(self):
        with self.lock:
            return [m["host"] for m in self.mains]

    def status(self):
        with self.lock:
            if self.phase == "survey":
                return "线路测试中"
            return "优选 " + "+".join(short_host(m["host"]) for m in self.mains) if self.mains else "无优选线路"

    # ---------- 分片分配 ----------

    def _fallback(self, dead):
        for h in self.cands + self.pool + self.ladder:
            if h not in dead:
                return h
        return FIXED_HOST

    def assign(self):
        """新分片用哪条线路: 测试阶段让每条线路的连接数/测试时间尽量均衡; 之后按各线路的目标并发补缺口。"""
        with self.lock:
            dead = self.c.health.dead_set()
            h = None
            if self.phase == "survey":
                alive = [x for x in self.cands if x not in dead]
                if alive:
                    h = min(alive, key=lambda x: (self.live.get(x, 0), self.expo.get(x, 0.0), self.cands.index(x)))
            else:
                bk = None
                for x, t in self.targets.items():
                    if x in dead:
                        continue
                    k = (-(t - self.live.get(x, 0)), 0 if self._is_main(x) else 1,
                         self.pool.index(x) if x in self.pool else 99)
                    if bk is None or k < bk:
                        h, bk = x, k
            if h is None:
                h = self._fallback(dead)
            self.live[h] = self.live.get(h, 0) + 1
            return h

    def best_recent(self, avoid=(), now=None, window=60, min_samples=15, fresh=120):
        """当前最快线路每个连接的速度 (B/s): 最近 window 秒有足够记录、最近 fresh 秒内还在用的线路里最快的;
        都没有就用优选线路过去 10 分钟的平均。返回 (线路, 速度) 或 None。用来判断卡住的分片要不要立刻换到更快的线路。"""
        now = now or time.time()
        with self.lock:
            dead = self.c.health.dead_set()
            best = None
            for h, dq in self.series.items():
                if h in avoid or h in dead or not dq or now - dq[-1][0] > fresh:
                    continue
                vals = [per for (t, tot, per, a) in dq if t > now - window]
                if len(vals) >= min_samples:
                    v = sum(vals) / len(vals)
                    if best is None or v > best[1]:
                        best = (h, v)
            if best is None:
                for m in self.mains:
                    h = m["host"]
                    if h in avoid or h in dead:
                        continue
                    st = self.stat(h, window=600, now=now)
                    if st and (best is None or st[1] > best[1]):
                        best = (h, st[1])
            return best

    def order_for_hedge(self, avoid=()):
        """末尾给分片追加并发线路时的候选顺序: 优选线路在前, 其余按稳定速度从高到低。"""
        with self.lock:
            dead = self.c.health.dead_set()
            av = set(avoid) | dead
            out = [m["host"] for m in self.mains if m["host"] not in av]
            rest = [h for h in self.pool + self.cands if h not in av and h not in out]
            seen, uniq = set(), []
            for h in rest:
                if h not in seen:
                    seen.add(h)
                    uniq.append(h)
            now = time.time()

            def key(h):
                s = self.stat(h, window=self.round_secs, now=now)
                return -(s[0] if s else -1.0)
            uniq.sort(key=key)
            return out + uniq

    # ---------- 每秒一次 ----------

    def tick(self, now=None):
        now = now or time.time()
        with self.lock:
            dt = max(now - self.last_t, 0.2)
            self.last_t = now
            for h in set(self.act) | set(self.bytes):
                b = self.bytes.get(h, 0)
                d = b - self.last_bytes.get(h, 0)
                self.last_bytes[h] = b
                a = self.act.get(h, 0)
                if a > 0:
                    tot = max(0, d) / dt
                    self.series.setdefault(h, collections.deque(maxlen=1500)).append((now, tot, tot / a, a))
                    self.expo[h] = self.expo.get(h, 0.0) + dt
            self._step(now)

    def _step(self, now):
        dead = self.c.health.dead_set()
        for m in list(self.mains):
            if m["host"] in dead:
                self.mains.remove(m)
                self._log("优选线路 %s 进入冷却, 退出优选" % short_host(m["host"]))
        self.probe_lines = [p for p in self.probe_lines if p["host"] not in dead]
        if self.phase == "survey":
            self._survey(now, dead)
        else:
            self._steady(now, dead)

    def _ranked(self, hosts, **kw):
        out = []
        for h in hosts:
            s = self.stat(h, **kw)
            if s:
                out.append((s[0], h, s))
        out.sort(key=lambda x: (-x[0], hosts.index(x[1])))
        return out

    def _choose(self, ranked, now, title):
        """按排名选出最多 2 条优选线路: 第二名差 20% 以内才一起取。"""
        mains = [ranked[0]]
        note = ""
        if len(ranked) > 1:
            s1, s2 = ranked[0][0], ranked[1][0]
            gap = (1 - s2 / s1) if s1 > 0 else 1.0
            if s1 > 0 and gap <= LINE_TOL:
                mains.append(ranked[1])
                note = "第二名 %s 只差 %.0f%% (在 %d%% 以内), 两条都取" % (short_host(ranked[1][1]), gap * 100, int(LINE_TOL * 100))
            else:
                note = "第二名 %s 比第一名差 %.0f%% (超过 %d%%), 只取第一名" % (short_host(ranked[1][1]), gap * 100, int(LINE_TOL * 100))
        self.mains = [self._entry(h, now, True) for (_, h, _) in mains]
        self.phase = "steady"
        self.t_sel = now
        self.last_check = now
        self.probe_lines = []
        self._log("%s: %s -> 优选 %s; %s" % (
            title,
            ", ".join("%s %s/s" % (short_host(h), convert_size(s[0], 1)) for (_, h, s) in ranked[:6]),
            " + ".join(short_host(h) for (_, h, _) in mains), note or "只有一条线路有数据"))

    def _survey(self, now, dead):
        alive = [h for h in self.cands if h not in dead]
        el = now - self.t_survey
        if el < self.round_secs:
            return
        have = self._ranked(alive, since=self.t_survey, now=now)
        if len(have) < len(alive) and el < self.round_secs * 2.5:
            return  # 并发少时线路要轮流测, 等每条线路都有足够的数据
        if have:
            self._choose(have, now, "线路测试一轮结束 (%s)" % fmt_elapsed(el))
        else:
            h = self._fallback(dead)
            self.mains = [self._entry(h, now, True)]
            self.phase = "steady"
            self.t_sel = now
            self.last_check = now
            self._log("线路测试一轮结束但没有足够数据, 先用 %s" % short_host(h))
        self._targets(now, dead)  # 选出后立刻算各线路的目标并发, 不空一秒

    def _steady(self, now, dead):
        if not self.mains:
            order = [h for h in self.cands + self.pool if h not in dead]
            seen = set()
            order = [h for h in order if not (h in seen or seen.add(h))]
            ranked = self._ranked(order, window=self.round_secs, now=now)
            if ranked:
                self._choose(ranked, now, "优选线路都不可用, 按最近 %d 秒的记录重新选" % int(self.round_secs))
            else:
                self.phase = "survey"
                self.t_survey = now
                self.expo = {}
                self.probe_lines = []
                self._log("优选线路都不可用且没有可用记录, 重新测试一轮")
                return
        for m in list(self.mains):
            if m["verify_until"] and now >= m["verify_until"]:
                self._verify(m, now)
        if len(self.mains) == 2 and now - self.last_check >= self.round_secs:
            self._check_mains(now)
        self._rotate(now, dead)
        self._targets(now, dead)

    def _verify(self, m, now):
        """新晋升的优选线路并发增多跑了一段时间后验证: 每个连接的速度不如另一条优选线路 -> 冷却 (可能是单 IP 限速)。"""
        m["verify_until"] = None
        others = [x for x in self.mains if x is not m and x["confirmed"]]
        since = now - self.verify_secs / 2.0  # 只看验证窗口的后半段 (并发已经涨起来之后), 刚开始并发还少的样本会让新线路显得更好
        s_new = self.stat(m["host"], since=since, now=now)
        refs = [self.stat(x["host"], since=since, now=now) for x in others]
        refs = [r for r in refs if r]
        if not others or not s_new or not refs:
            m["confirmed"] = True
            return
        s_ref = max(r[0] for r in refs)
        if s_new[0] < (1 - LINE_TOL) * s_ref:
            self.mains.remove(m)
            self.c.health.cool(m["host"])
            self._log("线路 %s 晋升后并发增多跑了 %s, 每个连接稳定速度 %s/s 不如 %s 的 %s/s (差 %.0f%%), 可能是对单 IP 限速, 进入冷却 %d 秒" % (
                short_host(m["host"]), fmt_elapsed(now - m["t0"]), convert_size(s_new[0], 1),
                "+".join(short_host(x["host"]) for x in others), convert_size(s_ref, 1),
                (1 - s_new[0] / s_ref) * 100 if s_ref > 0 else 0, int(self.c.health.cooldown)))
        else:
            m["confirmed"] = True
            self._log("线路 %s 验证通过 (每个连接稳定速度 %s/s, 另一条优选 %s/s), 保留为优选线路" % (
                short_host(m["host"]), convert_size(s_new[0], 1), convert_size(s_ref, 1)))

    def _check_mains(self, now):
        """两条优选线路长期差距过大 (20% 以上): 弱的退回测速线路 (不冷却)。"""
        self.last_check = now
        if not all(m["confirmed"] for m in self.mains):
            return
        st = [(self.stat(m["host"], window=self.round_secs, now=now), m) for m in self.mains]
        if any(s is None for s, _ in st):
            return
        st.sort(key=lambda x: x[0][0])
        weak, strong = st[0], st[1]
        if strong[0][0] > 0 and weak[0][0] < (1 - LINE_TOL) * strong[0][0]:
            self.mains.remove(weak[1])
            self._log("两条优选线路差距过大: %s %s/s 比 %s %s/s 差 %.0f%%, %s 退回测速线路" % (
                short_host(weak[1]["host"]), convert_size(weak[0][0], 1), short_host(strong[1]["host"]),
                convert_size(strong[0][0], 1), (1 - weak[0][0] / strong[0][0]) * 100, short_host(weak[1]["host"])))

    def _probe_slots(self, n):
        if self.probes_fixed:
            return max(1, self.probes_fixed)
        return 1 if n < 8 else 2

    def _next_probe(self, exclude):
        cands = [h for h in self.pool if h not in exclude]
        if not cands:
            return None
        cands.sort(key=lambda h: (self.last_probe.get(h, 0.0), self.pool.index(h)))
        return cands[0]

    def _rotate(self, now, dead):
        """测速线路测满一轮后和优选线路比; 明显更好就晋升, 否则轮到下一条。"""
        confirmed = [m for m in self.mains if m["confirmed"]]
        refs = [self.stat(m["host"], window=self.round_secs, now=now) for m in confirmed]
        refs = [r for r in refs if r]
        weak = min(r[0] for r in refs) if refs else None
        verifying = any(not m["confirmed"] for m in self.mains)
        for p in list(self.probe_lines):
            dwell = now - p["t0"]
            if dwell < self.round_secs:
                continue
            st = self.stat(p["host"], since=p["t0"], now=now)
            if st is None and dwell < self.round_secs * 2:
                continue  # 数据还不够, 再测一会儿
            self.probe_lines.remove(p)
            self.last_probe[p["host"]] = now
            if st and weak is not None and not verifying and st[0] > weak * PROMOTE_MARGIN:
                self._promote(p["host"], now, st, weak)
                verifying = True
            elif st:
                self._log("测速 %s %s: 每个连接稳定速度 %s/s, 优选线路最弱 %s/s, 不晋升" % (
                    short_host(p["host"]), fmt_elapsed(dwell), convert_size(st[0], 1),
                    convert_size(weak, 1) if weak is not None else "?")) if VERBOSE else None

    def _promote(self, host, now, st, weak):
        if len(self.mains) >= MAX_MAINS:
            cand = []
            for m in self.mains:
                s = self.stat(m["host"], window=self.round_secs, now=now)
                cand.append((s[0] if s else 0.0, m))
            cand.sort(key=lambda x: x[0])
            gone = cand[0][1]
            self.mains.remove(gone)
            tail = ", %s 退回测速线路" % short_host(gone["host"])
        else:
            tail = ""
        self.mains.append(self._entry(host, now, False))
        self._log("测速线路 %s 每个连接稳定速度 %s/s, 比优选线路最弱的 %s/s 好 %.0f%%, 晋升为优选线路%s (并发逐渐增多, %s 后验证)" % (
            short_host(host), convert_size(st[0], 1), convert_size(weak, 1), (st[0] / weak - 1) * 100 if weak > 0 else 0,
            tail, fmt_elapsed(self.verify_secs)))

    def _targets(self, now, dead):
        """各线路的目标并发: 优选线路的并发逐渐增多, 测速线路的并发逐渐减少到只留 1-2 个。"""
        N = max(1, self.c.gate.limit)
        mains = [m for m in self.mains if m["host"] not in dead]
        mh = {m["host"] for m in mains}
        pool = [h for h in self.pool if h not in mh and h not in dead]
        if not mains:
            self.targets = {}
            return
        P = self._probe_slots(N) if pool else 0
        P = max(0, min(P, N - len(mains)))
        full = N - P
        q, r = divmod(full, len(mains))
        tg, used = {}, 0
        for i, m in enumerate(mains):
            share = q + (1 if i < r else 0)
            ramp = 1.0 if self.ramp_secs <= 0 else min(1.0, (now - m["t0"]) / self.ramp_secs)
            cur = share if m["base"] >= share else int(round(m["base"] + (share - m["base"]) * ramp))
            cur = max(1, min(share, cur))
            tg[m["host"]] = cur
            used += cur
        rest = N - used  # 优选线路还没涨满时, 多出来的并发分给测速线路 (随着并发涨起来逐渐减少)
        L = min(len(pool), max(P, rest)) if pool else 0
        self.probe_lines.sort(key=lambda p: p["t0"])
        while len(self.probe_lines) > L:
            self.probe_lines.pop()  # 去掉最新加入的
        while len(self.probe_lines) < L:
            h = self._next_probe(mh | {p["host"] for p in self.probe_lines} | dead)
            if not h:
                break
            self.probe_lines.append({"host": h, "t0": now})
        L = len(self.probe_lines)
        if L:
            pq, pr = divmod(rest, L)
            for i, p in enumerate(self.probe_lines):
                tg[p["host"]] = pq + (1 if i < pr else 0)
        else:
            i = 0
            while rest > 0:  # 没有可测速的线路: 并发全给优选线路
                h = mains[i % len(mains)]["host"]
                tg[h] += 1
                rest -= 1
                i += 1
        self.targets = tg

    def summary(self):
        with self.lock:
            out = []
            for h, dq in self.series.items():
                vals = [per for (_, _, per, _) in dq]
                if not vals:
                    continue
                out.append("%s%s: 每连接平均 %s/s, 记录 %d 秒%s" % (
                    short_host(h), "(优选)" if self._is_main(h) else "", convert_size(sum(vals) / len(vals), 1), len(vals),
                    ", 冷却中" if self.c.health.is_dead(h) else ""))
            return out


class SliceBody:
    """分片请求体: 边读文件边发送, 不把整片装进内存 (multipart 头 + 文件片段 + 尾)。
    每读出一块文件数据就回调 progress(n), 用来得到真实的实时上传字节数。"""

    def __init__(self, path, offset, n, head, tail, progress=None, cancel=None, deadline=None):
        self.f = open(path, "rb")
        self.f.seek(offset)
        self.left = n
        self.head, self.tail = head, tail
        self.length = len(head) + n + len(tail)
        self.progress = progress
        self.cancel = cancel
        self.deadline = deadline
        self.sent = 0  # 本次尝试已发出的文件字节数

    def _check_cancel(self):
        if self.deadline and time.time() >= self.deadline:
            raise TimeoutError("超过分片时限")
        if self.cancel is not None and self.cancel.is_set():
            raise TimeoutError(self.cancel.reason or "分片尝试被中断")

    def read(self, size=-1):
        self._check_cancel()
        if size is None or size < 0:
            size = self.length
        out = b""
        if self.head:
            out, self.head = self.head[:size], self.head[size:]
            size -= len(out)
        if size > 0 and self.left > 0:
            try:
                chunk = self.f.read(min(size, self.left))
            except OSError as e:
                raise LocalFileError("读取本地文件失败: %s" % e)
            if not chunk:
                raise LocalFileError("读取本地文件失败 (文件被截断?)")
            self.left -= len(chunk)
            self.sent += len(chunk)
            if self.progress:
                self.progress(len(chunk))
            out += chunk
            size -= len(chunk)
        if size > 0 and self.left == 0 and self.tail:
            t, self.tail = self.tail[:size], self.tail[size:]
            out += t
        return out

    def close(self):
        self.f.close()


def slice_md5(path, offset, n):
    h = hashlib.md5()
    with open(path, "rb") as f:
        f.seek(offset)
        left = n
        while left > 0:
            chunk = f.read(min(MB, left))
            if not chunk:
                break
            h.update(chunk)
            left -= len(chunk)
    return h.hexdigest()


class Cancel:
    """一次分片尝试的取消开关。set() 除了打标记, 还会直接关掉正在使用的 socket,
    这样卡在 send/recv 里的线程也能立刻被打断 (而不是等到 socket 超时)。"""

    def __init__(self):
        self._ev = threading.Event()
        self.reason = ""
        self.kind = ""  # "nodata": 一直没有数据 (按完全连不上算); "deadline": 超过整体时限 (按太慢算); "lost": 并发竞速输了 (不算失败)
        self._conn = None
        self._lock = threading.Lock()

    def attach(self, conn):
        with self._lock:
            self._conn = conn
        if self._ev.is_set():
            self._kill()

    def _kill(self):
        with self._lock:
            c = self._conn
        if c is None:
            return
        try:
            if c.sock is not None:
                c.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            c.close()
        except Exception:
            pass

    def set(self, reason, kind=""):
        if not self.reason:
            self.reason = reason
            self.kind = kind
        self._ev.set()
        self._kill()

    def is_set(self):
        return self._ev.is_set()


class Inflight:
    """正在发送的分片尝试 (同一个分片并发竞速时有多个, 以 key 区分)。
    单次时限一到就中断本次尝试 (是否换线由 upload_slice 按连续次数决定)。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}
        self.tick = 0
        self.explained = False

    def begin(self, key, seq, host, cancel, size, budget=None, ext=False, ref=0.0):
        now = time.time()
        with self.lock:
            self.items[key] = {
                "seq": seq,
                "host": norm_host(host) or host,
                "cancel": cancel,
                "t0": now,
                "last": now,
                "sent": 0,
                "size": size,
                "budget": budget,
                "ext": ext,  # 这次尝试是否 "时限自动调大"
                "ref": ref,  # 自动调大时用的参考总速度
            }

    def add(self, key, n):
        if n <= 0:
            return
        with self.lock:
            st = self.items.get(key)
            if not st or st["cancel"].is_set():
                return
            st["sent"] += n
            st["last"] = time.time()

    def end(self, key):
        with self.lock:
            self.items.pop(key, None)

    def poll(self, timeout, nodata, sel, log_fn=None, total=0):
        """每秒由 guard 线程调用一次。
        - nodata (默认 6 秒): 数据还没发完时, 连续这么久没有任何新字节 (含一个字节都没发出去) -> 立刻中断
        - timeout (-timeout): 单次尝试总时限, 到点不管快慢都中断 (数据发完后等服务器响应也受它限制)
        timeout / nodata 可以是数字, 也可以是函数 f(分片大小, 是否自动调大, 参考速度) -> 秒 (速度低时自动调大, 每秒重新算, 在传的分片也跟着变)。"""
        if not callable(timeout) and not callable(nodata) and not (timeout and timeout > 0) and not (nodata and nodata > 0):
            return
        tf = timeout if callable(timeout) else (lambda size, ext, ref, v=timeout: v)
        nf = nodata if callable(nodata) else (lambda size, ext, ref, v=nodata: v)
        now = time.time()
        self.tick += 1
        with self.lock:
            notes, by_host = [], {}
            for key, st in self.items.items():
                if st["cancel"] is None or st["cancel"].is_set():
                    continue
                seq = st["seq"]
                el = now - st["t0"]
                idle = now - st["last"]
                spd = st["sent"] / el if el >= 0.3 else 0.0
                if el >= 5 and spd > 0:
                    by_host.setdefault(st["host"], []).append(spd)
                budget = st.get("budget") or tf(st["size"], st["ext"], st["ref"])
                nd = nf(st["size"], st["ext"], st["ref"])
                fully_sent = st["size"] > 0 and st["sent"] >= st["size"]
                if budget and el >= budget:
                    st["cancel"].set("超过时限 %ds" % int(budget), "deadline")
                    notes.append((seq, "deadline", st["host"], spd, el, budget, st["sent"]))
                elif nd and nd > 0 and not fully_sent and idle >= nd:
                    st["cancel"].set("超过 %d 秒没有任何新数据" % int(nd), "nodata")
                    notes.append((seq, "nodata", st["host"], spd, el, nd, st["sent"]))
        if sel and self.tick % 5 == 0:
            for h, spds in by_host.items():
                sel.note_live(h, mean(spds))
        if not log_fn:
            return
        for seq, kind, host, spd, el, limit, sent in notes:
            if kind == "nodata":
                log_fn("分片 %d/%d 超过 %ds 没有任何新数据 (已发 %s, 线路 %s, 用时 %s), 中断本次尝试" % (
                    seq + 1, total or (seq + 1), int(limit), convert_size(sent, 2), short_host(host), fmt_elapsed(el)))
            else:
                log_fn("分片 %d/%d 超过时限 %ds 仍未完成 (速度 %s/s, 线路 %s, 用时 %s), 中断本次尝试" % (
                    seq + 1, total or (seq + 1), int(limit), convert_size(spd, 1), short_host(host), fmt_elapsed(el)))


def is_timeout(e):
    if isinstance(e, (socket.timeout, TimeoutError)):
        return True
    if isinstance(e, urllib.error.URLError) and isinstance(getattr(e, "reason", None), (socket.timeout, TimeoutError)):
        return True
    return "timed out" in str(e).lower()


class ApiError(Exception):
    def __init__(self, code, body):
        self.code = code
        self.body = body
        super().__init__("百度接口错误 errno=%s: %s" % (code, body))


def classify_failure(e, cancel, sent):
    """判定一次分片尝试失败的类型。返回 (类别, 是否完全连不上, 标签):
      api   接口返回 errno / 响应不是 JSON... 线路是通的
      local 本地文件错误, 跟线路无关
      slow  有数据发出去, 但超过时限没传完 (太慢)
      conn  连不上 / 连续无数据 / 传到一半中断。其中 "完全连不上" (一个字节没发出去, 或连续 nodata 秒无数据) 才计入线路冷却"""
    if isinstance(e, ApiError):
        return "api", False, "接口报错"
    if isinstance(e, LocalFileError):
        return "local", False, "本地文件错误"
    timed_out = is_timeout(e) or cancel.is_set()
    if timed_out and sent > 0 and cancel.kind != "nodata":
        return "slow", False, "太慢"
    if cancel.kind == "nodata":
        return "conn", True, "无数据"
    if sent == 0:
        return "conn", True, "连不上"
    return "conn", False, "传输中断"


class SliceProgress:
    """同一个分片的多个并发尝试合并计数: 只把 '最快那一路已传的字节' 计入进度/速度,
    重复上传的字节不会虚报速度; 某一路失败/被取消时它的字节被扣掉 (负数), 整轮失败则全部回滚。"""

    def __init__(self, cb):
        self.lock = threading.Lock()
        self.cb = cb
        self.sent = {}
        self.best = 0

    def add(self, aid, n):
        with self.lock:
            cur = max(0, self.sent.get(aid, 0) + n)
            self.sent[aid] = cur
            nb = max(self.sent.values())
            d = nb - self.best
            self.best = nb
        if d and self.cb:
            self.cb(d)


class SliceRace:
    """同一个分片在一轮里同时走多条线路 (重试时的 c10 c9 c8 ..., 总速度偏低时追加的并发线路, 智能择优的并发测速),
    谁先上传成功谁赢, 其余的立刻中断 (关 socket), 不再传这个分片。被中断的线路不算失败。
    每条线路各自一个线程; 调用 run() 的线程负责等结果, 并按 hedge_fn 的判断追加新线路。"""

    def __init__(self, client, remote, upload_id, seq, src, agg, inflight, limit, report, rnd, on_partial, lg, label,
                 force_plain=False):
        self.c = client
        self.force_plain = force_plain  # True: 这一轮的尝试一律不自动调大时限 (立刻换线路重试时)
        self.rerolled = None  # 被立刻换线路时 {"host": 新线路, "why": 原因}
        self.remote, self.upload_id, self.seq, self.src = remote, upload_id, seq, src
        self.agg, self.inflight, self.limit = agg, inflight, limit
        self.report, self.rnd, self.on_partial = report, rnd, on_partial
        self.lg, self.label = lg, label
        self.cv = threading.Condition()
        self.items = []
        self.winner = None
        self.t0 = time.time()
        self.last_launch = self.t0
        self.next_aid = 0

    def alive_hosts(self):
        with self.cv:
            return [it["host"] for it in self.items if it["res"] is None]

    def all_hosts(self):
        with self.cv:
            return [it["host"] for it in self.items]

    def launch(self, host, hedge=False):
        with self.cv:
            if self.winner is not None:
                return False
            ext, ref = self.c.roll_extension(self.force_plain)  # 每次尝试都重新掷一次: 40% 概率时限自动调大
            it = {"aid": self.next_aid, "host": host, "cancel": Cancel(), "t0": time.time(), "res": None,
                  "stat": {"sent": 0, "ext": ext, "ref": ref}, "hedge": hedge, "thread": None,
                  "ext": ext, "ref": ref, "sent": 0}
            self.next_aid += 1
            self.items.append(it)
            self.last_launch = it["t0"]
        if hedge:
            self.c.hedge_enter()
        th = threading.Thread(target=self._run, args=(it,), daemon=True)
        it["thread"] = th
        th.start()
        return True

    def _run(self, it):
        c = self.c
        host, cancel, aid = it["host"], it["cancel"], it["aid"]
        key = (self.seq, aid)
        t0 = it["t0"]
        # 时限由 guard 线程每秒按当前速度重新算 (Inflight.poll 的函数时限), 这里不再设固定截止时间;
        # 没有 guard (inflight 为空) 时才用开始时算出的时限的 2 倍当保底
        deadline = (t0 + self.limit * 2) if (self.limit and self.inflight is None) else None
        if self.inflight is not None:
            self.inflight.begin(key, self.seq, host, cancel, self.src[2], None, it["ext"], it["ref"])
        lm = c.lines  # 线路管理: 每秒按线路统计每个连接的平均速度
        if lm is not None:
            lm.enter(host)

        def prog(k):
            self.agg.add(aid, k)
            it["sent"] = max(0, it["sent"] + k)
            if k > 0:
                if self.inflight is not None:
                    self.inflight.add(key, k)
                if lm is not None:
                    lm.add_bytes(host, k)

        try:
            body = c.post_slice(host, self.remote, self.upload_id, self.seq, self.src, prog, cancel, deadline, it["stat"])
            res = {"ok": True, "body": body}
        except Exception as e:
            res = {"ok": False, "err": e}
        finally:
            if lm is not None:
                lm.leave(host)
            if self.inflight is not None:
                self.inflight.end(key)
            if it["hedge"]:
                c.hedge_leave()
        el = time.time() - t0
        sent = it["stat"].get("sent", 0)
        res["el"], res["sent"] = el, sent

        won = False
        losers = []
        if res["ok"]:
            with self.cv:
                if self.winner is None:
                    self.winner = it
                    won = True
                    losers = [o for o in self.items if o is not it and o["res"] is None]
                    for o in losers:
                        o["cancel"].set("同一分片已被线路 %s 先传完" % short_host(host), "lost")
                it["res"] = res
                self.cv.notify_all()
            if won:
                c.health.ok(host)
                if self.report:
                    self.report(host, self.src[2], el, True, self.rnd)
                if losers and self.lg:
                    self.lg("%s 线路 %s 先传完 (用时 %.1fs), 其余线路 %s 不再传这个分片" % (
                        self.label, short_host(host), el, "+".join(short_host(o["host"]) for o in losers)))
            return

        e = res["err"]
        if cancel.kind in ("lost", "reroll"):
            res["lost"] = True  # 输了竞速 / 被立刻换线路: 不算失败, 不动线路冷却/连续计数
            if cancel.kind == "lost" and self.on_partial and sent > 0 and el >= 3:
                try:
                    self.on_partial(host, sent, el)  # 没传完, 按已传部分估个速度给智能择优参考
                except Exception:
                    pass
        else:
            cls, down, lab = classify_failure(e, cancel, sent)
            res.update(cls=cls, down=down, label=lab, timed_out=(is_timeout(e) or cancel.is_set()))
            if down:
                c.health.fail(host)  # 只有完全连不上才计入线路冷却
            elif cls != "local":
                c.health.ok(host, False)  # 线路是通的: 清零连续计数, 不冷却
            if self.report and cls not in ("api", "local"):
                self.report(host, 0, el, False, self.rnd, down)
        with self.cv:
            it["res"] = res
            self.cv.notify_all()

    def run(self, hosts, hedge_fn=None, on_hedge=None):
        self.c.reg_race(self)
        try:
            self._loop(hosts, hedge_fn, on_hedge)
        finally:
            self.c.unreg_race(self)

    def _loop(self, hosts, hedge_fn=None, on_hedge=None):
        for h in hosts:
            self.launch(h)
        while True:
            with self.cv:
                if self.winner is not None or all(it["res"] is not None for it in self.items):
                    break
                self.cv.wait(1.0)
                if self.winner is not None or all(it["res"] is not None for it in self.items):
                    break
            if hedge_fn:
                h = hedge_fn(self)
                if h and self.launch(h, hedge=True):
                    if self.lg:
                        self.lg("%s 只剩最后几个分片且速度远低于最高网速 (最高 %s/s), 同一分片追加并发线路 %s (已有 %s)" % (
                            self.label, convert_size(self.c.netmon.best(), 2), short_host(h),
                            "+".join(short_host(x) for x in self.alive_hosts() if x != h)))
                    if on_hedge:
                        on_hedge(self.alive_hosts())
        with self.cv:
            for it in self.items:
                if it["res"] is None:
                    it["cancel"].set("本轮已结束", "lost")
        end = time.time() + 1.5
        for it in self.items:
            if it["thread"] is not None:
                it["thread"].join(max(0.0, end - time.time()))


def convert_size(n, prec=6):
    n = int(n or 0)
    if n < 0:
        return "0B"
    if n < KB:
        return "%dB" % n
    if n < MB:
        return "%.*fKB" % (prec, n / KB)
    if n < GB:
        return "%.*fMB" % (prec, n / MB)
    if n < KB * GB:
        return "%.*fGB" % (prec, n / GB)
    if n < MB * GB:
        return "%.*fTB" % (prec, n / (MB * GB))
    return "%.*fPB" % (prec, n / (GB * GB))


def policy_rtype(policy):
    return "2" if policy == SKIP else "3"


def same_size_policy(policy):
    return policy in (SIZE, RSYNC)


def block_size_of(size):
    if size >= MAX_THRESHOLD:
        base = MAX_BLOCK
    elif size >= MID_THRESHOLD:
        base = MID_BLOCK
    else:
        base = MIN_BLOCK
    if block_count(size, base) > MAX_SLICES:  # 分片数最多 MAX_SLICES, 超过就加大分片, 按 MB 向上取整
        need = -(-size // MAX_SLICES)
        base = -(-need // MB) * MB
    return base


def block_count(size, block):
    if size <= 0 or block <= 0:
        return 1
    n = size // block + (1 if size % block else 0)
    return max(1, n)


def resolve_remote(dest, local_file):
    name = os.path.basename(local_file)
    clean = posixpath.normpath("/" + dest.lstrip("/"))
    if dest.endswith("/") or posixpath.basename(clean) != name:
        return posixpath.join(clean, name)
    return clean


def path_legal(name):
    return bool(name) and name not in (".", "..") and not any(c in name for c in ':"?<>|')


def truncate(b, n=200):
    if isinstance(b, bytes):
        b = b.decode("utf-8", "replace")
    s = (b or "").strip()
    if not s:
        return "空响应"
    return s if len(s) <= n else s[:n] + "..."


def parse_api_code(body):
    try:
        data = json.loads(body)
    except Exception:
        return None, False
    code = int(data.get("errno") or 0)
    if code == 0 and data.get("error_code"):
        code = int(data["error_code"])
    return code, True


def fmt_elapsed(sec):
    sec = max(0, sec)
    if sec >= 3600:
        s = int(sec)
        return "%dh%dm%ds" % (s // 3600, (s % 3600) // 60, s % 60)
    if sec >= 60:
        s = int(sec)
        return "%dm%ds" % (s // 60, s % 60)
    return "%.1fs" % sec


def err_text(e, n=160):
    if isinstance(e, ApiError):
        return "errno=%s %s" % (e.code, truncate(e.body, n))
    return "%s: %s" % (type(e).__name__, truncate(str(e), n))


class Client:
    def __init__(self, cfg_path, parallel=4, rotate_host=False, norefresh=False, slice_timeout=60.0,
                 line_host=None, smart=True, prefer=DEFAULT_PREFER, probes=0,
                 conn_switch=CONN_SWITCH, slow_switch=SLOW_SWITCH, ladder_top=LADDER_TOP, api_fallback=True,
                 nodata_timeout=NODATA_TIMEOUT, cooldown=HOST_COOLDOWN, cool_fails=COOL_FAILS,
                 transfers=1, race_width=RACE_WIDTH, hedge_after=HEDGE_AFTER, smart_retries=SMART_RETRIES,
                 cap_after=CAP_AFTER, cap_window=CAP_WINDOW, slow_drop=SLOW_DROP,
                 smart_slow_secs=SMART_SLOW_SECS, timeout_factor=TIMEOUT_FACTOR, timeout_max=0,
                 par_min=PAR_MIN, slice_time=PAR_SLICE_TIME, par_window=PAR_WINDOW, auto_parallel=True,
                 slice_time_max=PAR_SLICE_TIME_MAX, tail_slices=TAIL_SLICES, tail_slow=TAIL_SLOW,
                 line_round=LINE_ROUND, line_verify=LINE_VERIFY, line_ramp=LINE_RAMP, min_line_samples=MIN_LINE_SAMPLES,
                 ext_prob=EXT_PROB):
        self.cfg_path = cfg_path
        self.parallel = parallel if parallel > 0 else 20
        self.transfers = max(1, int(transfers))
        self.total_conc = self.parallel * self.transfers  # 同时上传的分片数上限 (所有文件合计)
        self.rotate_host = rotate_host
        self.norefresh = norefresh
        self.slice_timeout = slice_timeout if slice_timeout and slice_timeout > 0 else None  # 最低时限, 速度低时自动调大
        self.timeout_factor = max(1.0, float(timeout_factor))
        self.timeout_max = max(0.0, float(timeout_max or 0))  # 0 = 不设上限
        self.cur_block = 0  # 当前分片大小, 监控线程用它报告自动时限
        self._tlog = None
        self.ext_prob = min(1.0, max(0.0, float(ext_prob)))  # 每次尝试 "时限自动调大" 的概率, 其余按 -timeout 到点换线路
        self.last_reroute = {}  # 分片序号 -> 上次立刻换线路的时间
        self.conn_switch = max(1, int(conn_switch))  # 连续几次连不上就换线路
        self.slow_switch = max(1, int(slow_switch))  # 分片连续几次太慢就换线路
        self.ladder_top = max(1, int(ladder_top))  # 阶梯起点 c<ladder_top>
        self.api_fallback = bool(api_fallback)  # 普通接口是否启用阶梯切换
        self.nodata_timeout = float(nodata_timeout) if nodata_timeout and nodata_timeout > 0 else None  # 零速度快速超时
        self.health = HostHealth(cooldown, cool_fails)  # 全局线路冷却 (任何模式都生效, 只统计完全连不上)
        self.lock = threading.Lock()
        self.refreshed_at = 0.0

        # 单个分片重试的并发 / 末尾分片加并发 / 指定线路时扩展到全部线路的触发
        self.race_width = max(1, int(race_width))  # 同一分片最多同时走几条线路, 1 = 不并发
        self.hedge_after = max(1.0, float(hedge_after))
        self.tail_slices = max(0, int(tail_slices))
        self.tail_slow = min(0.95, max(0.05, float(tail_slow)))
        self.hedges_active = 0
        self.hlock = threading.Lock()
        self.races = set()  # 正在进行的分片竞速 (末尾加并发时, 空闲名额先给最慢的分片)
        self.smart_retries = max(1, int(smart_retries))
        self.retry_streak = 0  # 所有分片连续重试总数, 任何一个分片上传成功就清零
        self.rlock = threading.Lock()
        self.expand_noted = False
        self._mon_stop = None
        self.netmon = NetMonitor(G_METER, cap_after, cap_window, slow_drop, smart_slow_secs)
        self.netmon.on_long_slow = self.expand_lines
        self.netmon.act_keep = max(PAR_WINDOW, float(par_window)) + 60
        self.gate = Gate(self.total_conc)  # 总并发闸门, 速度很低时被自动调小
        self.governor = ParallelGovernor(self, self.gate, par_min, slice_time, par_window, auto_parallel, slice_time_max)

        # -host 支持多条线路 (逗号分隔): 只在这几条里择优
        self.user_lines = []
        if not rotate_host:
            for x in str(line_host or "").split(","):
                h = norm_host(x)
                if h and h not in self.user_lines:
                    self.user_lines.append(h)
        self.user_line = bool(self.user_lines)  # 用户指定了线路
        self.line_host = self.user_lines[0] if self.user_lines else FIXED_HOST
        # 线路择优 (全局观): 测一轮 4 分钟, 优选最多 2 条, 逐渐加并发, 只留 1-2 个分片测其他线路
        self.smart = bool(smart) and not rotate_host
        self.lines = None
        if self.smart:
            self.lines = LineManager(self, self.user_lines, [x for x in str(prefer or "").split(",") if x.strip()],
                                     probes, line_round, line_verify, line_ramp, min_line_samples, self.ladder_top)
        self.dir_lock = threading.Lock()
        self.dirs_done = set()
        with open(cfg_path, "r", encoding="utf-8") as f:
            self.cfg = json.load(f)
        need = ("access_token",) if norefresh else ("client_id", "client_secret", "refresh_token")
        for k in need:
            if not self.cfg.get(k):
                raise SystemExit("config 中 %s 不能为空" % " / ".join(need))

    def ext_refs(self):
        """时限自动调大时可选的参考总速度: 最高网速的 2/3, 或过去 5 分钟的最高中位数 (每次尝试随机取一个, 应对网络波动);
        两个都还没有 (刚开始上传) 时用最近 60 秒的中位数; 都没有返回空列表 (按未知处理)。"""
        opts = []
        b = self.netmon.best()
        if b > 0:
            opts.append(b * 2.0 / 3.0)
        p5 = self.netmon.peak5()
        if p5 > 0:
            opts.append(p5)
        if not opts:
            r = self.netmon.ref_speed()
            if r > 0:
                opts.append(r)
        return opts

    def roll_extension(self, force_plain=False):
        """每次分片尝试 (包括每一轮重试换线路) 都重新掷一次: ext_prob (40%) 概率 "时限自动调大", 其余 60% 按 -timeout
        到点就换线路重试 (以前的逻辑)。返回 (是否自动调大, 自动调大用的参考总速度)。force_plain 时一律不调大。"""
        if force_plain or not self.slice_timeout or random.random() >= self.ext_prob:
            return False, 0.0
        opts = self.ext_refs()
        if not opts:
            return False, 0.0
        return True, random.choice(opts)

    def attempt_timeout(self, n, ext=False, ref=0.0):
        """一次分片尝试的时限 (秒)。没自动调大的就是 -timeout (到点换线路重试); 自动调大的按
        '分片大小 / 每片速度 x 倍数 + 10 秒' (每片速度 = 参考总速度 / 正在上传的分片数), 不会低于 -timeout。-timeout 0 返回 None。"""
        base = self.slice_timeout
        if not base:
            return None
        if ext and ref > 0 and n > 0:
            per = ref / max(1, G_ACTIVE.get())
            need = n / max(per, 1e-3) * self.timeout_factor + TIMEOUT_EXTRA
            if self.timeout_max > 0:
                need = min(need, self.timeout_max)
            base = max(base, need)
        return base

    def attempt_nodata(self, n, ext=False, ref=0.0):
        """无数据判定秒数: 默认 -nodata-timeout; 只有自动调大的尝试, 速度低时才至少等 3 x (NODATA_CHUNK 发完所需时间), 但不超过时限。"""
        base = self.nodata_timeout
        if not base:
            return None
        if ext and ref > 0:
            per = ref / max(1, G_ACTIVE.get())
            adapted = 3.0 * NODATA_CHUNK / max(per, 1e-3)
            t = self.attempt_timeout(n, ext, ref)
            if t:
                adapted = min(adapted, t)
            base = max(base, adapted)
        return base

    def is_extended(self, it, n):
        """这次尝试的时限真的被自动调大了 (掷中了 40% 并且算出来的时限明显长于 -timeout)。"""
        if not it.get("ext") or not self.slice_timeout:
            return False
        return self.attempt_timeout(n, True, it["ref"]) > self.slice_timeout * 1.05

    def first_host(self):
        """没有线路管理时 (-nosmart / -rotatehost), 分片第一次尝试用的线路: 指定了多条就随机选一条 (冷却中的跳过), 否则默认 c2。"""
        if self.user_lines:
            alive = [h for h in self.user_lines if not self.health.is_dead(h)] or self.user_lines
            return random.choice(alive)
        return self.line_host

    def expand_lines(self, reason):
        """指定了 -host 时: 连续太慢 / 连续重试太多, 扩展到全部线路并重新测试一轮。"""
        if self.lines is None:
            if not self.expand_noted:
                self.expand_noted = True
                log("line", "已满足扩展线路的条件 (%s), 但线路择优已关闭 (-nosmart / -rotatehost), 继续使用当前线路" % reason)
            return False
        return self.lines.expand(reason)

    def note_success(self):
        with self.rlock:
            self.retry_streak = 0

    def note_retry(self):
        with self.rlock:
            self.retry_streak += 1
            n = self.retry_streak
        if n > self.smart_retries:
            self.expand_lines("所有分片连续重试共 %d 次 (超过 %d 次, 期间没有任何分片上传成功)" % (n, self.smart_retries))

    def hedge_enter(self):
        with self.hlock:
            self.hedges_active += 1

    def hedge_leave(self):
        with self.hlock:
            self.hedges_active = max(0, self.hedges_active - 1)

    def reg_race(self, race):
        with self.hlock:
            self.races.add(race)

    def unreg_race(self, race):
        with self.hlock:
            self.races.discard(race)

    def _hedge_host(self, race, lad, pool=None):
        """上传只剩最后几个分片时, 如果速度远低于最高网速, 就用空出来的并发给剩下的分片追加并发线路 (同一个分片多条线路一起传)。
        返回线路, 不需要追加返回 None。条件:
          - 还没传完的分片数少于并发上限 (空出了并发名额); -tail-slices 设了数字时再限制不超过它
          - 当前速度 (最近 10 秒中位数) 低于最高网速的 tail_slow (默认 1/3), 即慢很多很多
          - 空闲名额 = 并发上限 - 剩余分片数 - 已追加的并发, 名额先给最慢的分片 (按这一轮已传字节 / 用时排序),
            这样名额比剩余分片少时也能帮到最卡的那几个
          - 每个分片最多同时 -race 条线路, 并且这一轮已经跑了 hedge_after 秒还没传完
        平时 (不是最后阶段) 完全不追加, 也不看 "速度低于最高网速 xx%"。"""
        if self.race_width <= 1:
            return None
        remaining = G_REMAIN.get()
        limit = self.gate.limit
        if remaining <= 0 or remaining >= limit:
            return None
        if self.tail_slices and remaining > self.tail_slices:
            return None
        cap = self.netmon.best()
        if cap <= 0 or self.netmon.med >= cap * self.tail_slow:
            return None
        if len(race.alive_hosts()) >= self.race_width:
            return None
        now = time.time()
        if now - race.last_launch < self.hedge_after or now - race.t0 < self.hedge_after:
            return None
        with self.hlock:
            free = limit - remaining - self.hedges_active
            others = list(self.races)
        if free <= 0:
            return None
        # 名额先给最慢的分片
        mine = race.agg.best / max(now - race.t0, 1e-3)
        slower = 0
        for r in others:
            if r is race or len(r.alive_hosts()) >= self.race_width or now - r.t0 < self.hedge_after:
                continue
            if r.agg.best / max(now - r.t0, 1e-3) < mine:
                slower += 1
        if slower >= free:
            return None
        avoid = set(race.all_hosts()) | self.health.dead_set()
        cand = None
        if pool is not None:  # -rotatehost: 从服务器列表里按顺序找
            for h in pool:
                if h not in avoid:
                    cand = h
                    break
        else:
            if self.lines is not None:
                for h in self.lines.order_for_hedge(avoid):  # 优选线路在前, 其余按稳定速度从高到低
                    if h not in avoid:
                        cand = h
                        break
            elif self.user_lines:
                ul = list(self.user_lines)
                random.shuffle(ul)
                for h in ul:
                    if h not in avoid:
                        cand = h
                        break
            if cand is None:
                got = ladder_take(lad, self.ladder_top, 1, avoid)
                cand = got[0] if got else None
        return cand

    def start_monitor(self):
        """后台线程: 每秒采样总速度 (最高网速探测), 统计每条线路每个连接的速度并调整各线路的并发, 自动调小并发, 报告自动时限。"""
        if self._mon_stop is not None:
            return
        self._mon_stop = threading.Event()
        stop = self._mon_stop

        def loop():
            while not stop.wait(1):
                try:
                    now = time.time()
                    self.netmon.tick(now, G_ACTIVE.get())
                    self._report_timeout()
                    self.governor.tick(now)
                    if self.lines is not None:
                        self.lines.tick(now)
                    self.reroute_tick(now)
                except Exception as e:
                    log("cap", "监控线程出错: %s" % e)

        threading.Thread(target=loop, daemon=True).start()

    def _report_timeout(self):
        """速度低到分片时限会被自动调大 (或恢复) 时打印一条, 变化超过 25% 才再打印。"""
        n = self.cur_block
        if not n or not self.slice_timeout or self.ext_prob <= 0:
            return
        refs = self.ext_refs()
        if not refs:
            return
        t_hi = self.attempt_timeout(n, True, min(refs))
        t_lo = self.attempt_timeout(n, True, max(refs))
        if t_hi > self.slice_timeout * 1.05:
            if self._tlog is None or abs(t_hi - self._tlog) / self._tlog > 0.25:
                b, p5 = self.netmon.best(), self.netmon.peak5()
                log("timeout", "速度较低: %s 分片每次尝试有 %d%% 概率时限自动调大到 %d~%d 秒 (参考速度随机取: 最高网速的 2/3 = %s/s, 过去 5 分钟最高中位数 = %s/s), "
                    "其余 %d%% 仍按 -timeout %d 秒到点换线路重试" % (
                        convert_size(n, 2), int(round(self.ext_prob * 100)), int(t_lo), int(t_hi),
                        convert_size(b * 2.0 / 3.0, 2), convert_size(p5, 2),
                        int(round((1 - self.ext_prob) * 100)), int(self.slice_timeout)))
                self._tlog = t_hi
        elif self._tlog is not None:
            log("timeout", "速度恢复, 分片时限不再需要自动调大 (-timeout %d 秒)" % int(self.slice_timeout))
            self._tlog = None

    # ---------- 立刻换线路重试 ----------

    def _attempt_speed(self, it, now):
        """一次尝试最近 10 秒的速度 (不足 3 秒用整体平均)。"""
        sp = it.setdefault("spd", collections.deque())
        sp.append((now, it["sent"]))
        while len(sp) > 2 and sp[1][0] <= now - 10:
            sp.popleft()
        t0, b0 = sp[0]
        dt = now - t0
        if dt >= 3:
            return max(0.0, (it["sent"] - b0) / dt)
        el = now - it["t0"]
        return it["sent"] / el if el >= 1 else 0.0

    def reroll(self, race, host, why):
        """让一个分片立刻换线路重试: 取消它这一轮所有的尝试 (不算失败), upload_slice 马上开下一轮, 下一轮不自动调大时限。"""
        with race.cv:
            if race.winner is not None or race.rerolled is not None:
                return False
            alive = [it for it in race.items if it["res"] is None]
            if not alive:
                return False
            avoid = set(it["host"] for it in race.items) | self.health.dead_set()
            if host is None:
                if self.lines is not None:
                    for h in self.lines.order_for_hedge(avoid):
                        if h not in avoid:
                            host = h
                            break
                if host is None:
                    host = ladder_pick(0, self.ladder_top, avoid)[0]
            race.rerolled = {"host": host, "why": why}
        self.last_reroute[race.seq] = time.time()
        for it in alive:
            it["cancel"].set("立刻换线路重试: %s" % why, "reroll")
        log("reroute", "分片 %d 立刻换线路重试: %s -> 线路 %s (%s)" % (
            race.seq + 1, "+".join(short_host(it["host"]) for it in alive), short_host(host), why))
        return True

    def reroute_tick(self, now):
        """每秒检查正在上传的分片 (只针对时限自动调大的):
        A) 保证至少有一个分片不在自动调大下上传: 所有在传的分片 (>= 2 个) 都在自动调大时, 把上传进度最小的立刻换线路重试
           (只剩 1 个分片时不强制, 否则网速真的很低时永远传不完)
        B) 自动调大的分片, 如果换到当前更快的线路 (比如 c2) 重新传完所需时间 < 继续传完所需时间的 60%, 就立刻换过去, 并同时调大并发上限。"""
        if not self.slice_timeout:
            return
        with self.hlock:
            races = list(self.races)
        active = []
        for r in races:
            with r.cv:
                alive = [it for it in r.items if it["res"] is None]
                ok = r.winner is None and r.rerolled is None and bool(alive)
            if not ok:
                continue
            for it in alive:
                it["speed"] = self._attempt_speed(it, now)
            active.append((r, alive))
        if not active:
            return

        def extended(r, alive):
            return all(self.is_extended(it, r.src[2]) for it in alive)

        # A) 至少一个不在自动调大下
        if len(active) >= 2 and not any(not extended(r, al) for r, al in active):
            r, al = min(active, key=lambda x: x[0].agg.best / max(1, x[0].src[2]))
            self.reroll(r, None, "所有在传的分片都在时限自动调大下, 进度最小的 (%.0f%%) 换线路重试, 保证至少一个不在自动调大下" % (
                100.0 * r.agg.best / max(1, r.src[2])))
            return
        # B) 换到更快的线路更划算
        if self.lines is None:
            return
        dead = self.health.dead_set()
        for r, al in active:
            if not extended(r, al) or now - r.t0 < REROUTE_MIN_AGE:
                continue
            if now - self.last_reroute.get(r.seq, 0.0) < REROUTE_COOLDOWN:
                continue
            fast = self.lines.best_recent(set(r.all_hosts()) | dead, now)
            if not fast:
                continue
            h, vf = fast
            size = r.src[2]
            v = max(it.get("speed", 0.0) for it in al)
            t_rem = max(0, size - r.agg.best) / max(v, 1.0)
            t_new = size / max(vf, 1.0) + 3.0
            if t_new < t_rem * REROUTE_GAIN:
                if self.reroll(r, h, "%s 每个连接 %s/s, 重新传约 %s, 比继续传完约 %s 快很多; 当前约 %s/s" % (
                        short_host(h), convert_size(vf, 1), fmt_elapsed(t_new), fmt_elapsed(t_rem), convert_size(v, 1))):
                    self.governor.boost(now)  # 同时调大并发上限
                    return

    def stop_monitor(self):
        if self._mon_stop is not None:
            self._mon_stop.set()

    def save(self):
        tmp = self.cfg_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.cfg_path)

    def _request(self, method, url, data=None, headers=None, timeout=30, retries=NET_RETRY, rotate=None):
        """发一次 HTTP 请求。网络层错误 (SSL 握手超时/连接重置/DNS 失败/超时等) 自动重试 retries 次。
        同一条线路连续 conn_switch (默认 2) 次连不上, 就按 c10 -> c9 -> c8 ... 倒序换线路 (只替换域名, 路径不变)。
        备用线路返回的不是 JSON 接口数据时当作失败, 继续换下一条。
        HTTP 错误码 (4xx/5xx) 在原线路上不重试, 原样返回交给上层解析。
        线路冷却只统计 "完全连不上" (urllib 在建立连接/握手/发送请求阶段抛出的 URLError);
        连上之后等响应超时、读响应中途断开等不算冷却。
        data 是一次性流 (分片上传) 时必须传 retries=1, 由 upload_slice 自己重试。"""
        retries = max(1, retries)
        if rotate is None:
            rotate = self.api_fallback
        u = urllib.parse.urlparse(url)
        base = "%s://%s" % (u.scheme, u.netloc)
        tail = url[len(base):]
        cur, fails, k, last = base, 0, 0, None
        for i in range(retries):
            req = urllib.request.Request(cur + tail, data=data, headers=headers or {}, method=method)
            req.add_header("User-Agent", UA)
            err = None
            down = False  # 是否 "完全连不上" (连接/握手阶段就失败)
            status, body = 0, b""
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    status, body = resp.status, resp.read()
            except urllib.error.HTTPError as e:
                status, body = e.code, e.read()
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError,
                    ssl.SSLError, http.client.HTTPException, OSError) as e:
                err = e
                down = isinstance(e, urllib.error.URLError)  # urllib 只把连接/握手/发送阶段的错误包成 URLError
            net_err = err is not None
            if err is None:
                if cur == base or looks_like_api(body):
                    self.health.ok(cur)
                    if cur != base:
                        log("net", "备用线路 %s 响应正常" % short_host(cur))
                    return status, body
                err = RuntimeError("备用线路 %s 返回的不是接口数据 (HTTP %d)" % (short_host(cur), status))
            last = err
            fails += 1
            if net_err:
                if down:
                    self.health.fail(cur)  # 完全连不上才算线路冷却; 备用线路返回非 JSON 只说明它不服务这个接口
                else:
                    self.health.ok(cur, False)  # 连上了, 只是响应慢/中途断开: 不冷却, 清零连续计数
            if i == retries - 1:
                break
            if rotate and fails >= self.conn_switch:
                nxt, k = ladder_pick(k, self.ladder_top, {cur, base} | self.health.dead_set())
                log("net", "请求失败 (%s: %s), 连续 %d 次连不上, 换线路 %s -> %s, 重试 %d/%d" % (
                    type(err).__name__, truncate(str(err), 80), fails, short_host(cur), short_host(nxt), i + 2, retries))
                cur, fails = nxt, 0
                time.sleep(1)
            else:
                wait = min(30, fails * 3)
                log("net", "请求失败 (%s: %s), 线路 %s, %d 秒后重试 %d/%d" % (
                    type(err).__name__, truncate(str(err), 80), short_host(cur), wait, i + 2, retries))
                time.sleep(wait)
        raise last

    def refresh(self):
        q = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": self.cfg["refresh_token"],
            "client_id": self.cfg["client_id"],
            "client_secret": self.cfg["client_secret"],
        })
        _, body = self._request("GET", "https://openapi.baidu.com/oauth/2.0/token?" + q, rotate=False)
        try:
            r = json.loads(body)
        except Exception:
            raise RuntimeError("刷新 token 返回无法解析: %s" % truncate(body))
        if r.get("error") or not r.get("access_token"):
            raise RuntimeError("刷新 token 失败: %s %s" % (r.get("error"), r.get("error_description")))
        self.cfg["access_token"] = r["access_token"]
        if r.get("refresh_token"):
            self.cfg["refresh_token"] = r["refresh_token"]
        self.cfg["expires_at"] = int(time.time()) + int(r.get("expires_in") or 0)
        self.refreshed_at = time.time()
        self.save()
        print("[token] 已用 refresh_token 刷新 access_token, 并写回 %s" % self.cfg_path, file=sys.stderr)

    def ensure_token(self, force=False):
        with self.lock:
            if self.norefresh:  # 只用 config 里的 access_token, 绝不刷新
                return
            # 并发时别的线程刚刷新过, 就直接用新 token, 避免 refresh_token 被重复消耗
            if force and self.cfg.get("access_token") and time.time() - self.refreshed_at < 10:
                return
            if force or not self.cfg.get("access_token") or time.time() > int(self.cfg.get("expires_at") or 0) - 300:
                if VERBOSE:
                    print("%s [token] 需要刷新 access_token (force=%s)" % (time.strftime("%H:%M:%S"), force),
                          file=sys.stderr)
                self.refresh()

    def with_auth(self, do):
        last = b""
        for attempt in range(2):
            self.ensure_token(attempt > 0)
            body = do(self.cfg["access_token"])
            last = body
            code, ok = parse_api_code(body)
            if not ok:
                raise RuntimeError("百度接口返回无法解析: %s" % truncate(body))
            if self.norefresh and code in EXPIRED_CODES:
                raise TokenExpired("access_token 无效或已过期 (errno=%s), 已启用 -norefresh 不会刷新, 请更新 config 里的 access_token" % code)
            if attempt == 0 and code in EXPIRED_CODES:
                if VERBOSE:
                    print("%s [token] 接口返回 token 过期 (errno=%s), 重新获取后重试" % (time.strftime("%H:%M:%S"), code),
                          file=sys.stderr)
                continue
            if code != 0:
                raise ApiError(code, body.decode("utf-8", "replace"))
            return body
        raise RuntimeError("鉴权失败")

    def post_form(self, token, method, form):
        url = "https://pan.baidu.com/rest/2.0/xpan/file?method=%s&access_token=%s" % (
            method, urllib.parse.quote(token, safe=""))
        data = urllib.parse.urlencode(form).encode()
        _, body = self._request("POST", url, data, {"Content-Type": "application/x-www-form-urlencoded"})
        return body

    def get_api(self, url):
        _, body = self._request("GET", url)
        return body

    def whoami(self):
        def do(token):
            q = urllib.parse.urlencode({"method": "uinfo", "access_token": token})
            return self.get_api("https://pan.baidu.com/rest/2.0/xpan/nas?" + q)
        r = json.loads(self.with_auth(do))
        return r.get("baidu_name") or r.get("netdisk_name") or "?", r.get("uk")

    def list_dir(self, directory):
        all_items = []
        start = 0
        while True:
            def do(token, start=start):
                q = urllib.parse.urlencode({
                    "method": "list", "access_token": token, "dir": directory,
                    "start": str(start), "limit": "1000", "order": "name",
                })
                return self.get_api("https://pan.baidu.com/rest/2.0/xpan/file?" + q)
            body = self.with_auth(do)
            try:
                items = json.loads(body).get("list") or []
            except Exception:
                raise RuntimeError("解析目录列表失败: %s" % truncate(body))
            all_items.extend(items)
            if len(items) < 1000:
                break
            start += 1000
        return all_items

    def check_exist(self, remote, content_md5=""):
        directory, name = posixpath.dirname(remote), posixpath.basename(remote)
        try:
            listing = self.list_dir(directory)
        except ApiError as e:
            if e.code in (-9, 31066):
                return "none", 0
            raise
        for e in listing:
            if e.get("server_filename") != name:
                continue
            if int(e.get("isdir") or 0) == 1:
                return "dir", 0
            if content_md5 and str(e.get("md5") or "").lower() == content_md5.lower():
                return "same", int(e.get("size") or 0)
            return "file", int(e.get("size") or 0)
        return "none", 0

    def mkdirp(self, remote_file):
        directory = posixpath.dirname(remote_file)
        if directory in ("/", ".", ""):
            return
        parts = []
        d = directory
        while d not in ("/", ".", ""):
            parts.append(d)
            d = posixpath.dirname(d)
        with self.dir_lock:  # 多文件并发时避免同时建同一个目录
            for p in reversed(parts):
                if p in self.dirs_done:
                    continue
                try:
                    self.with_auth(lambda token, p=p: self.post_form(token, "create", {
                        "path": p, "isdir": "1", "rtype": "0", "size": "0",
                    }))
                except ApiError as e:
                    if e.code not in (-8, -7, 31061):  # 已存在
                        raise
                self.dirs_done.add(p)

    def precreate(self, remote, sums, policy, rapid):
        form = {
            "path": remote,
            "size": str(sums["size"]),
            "isdir": "0",
            "autoinit": "1",
            "rtype": policy_rtype(policy),
            "block_list": json.dumps(sums["blocks"]),
            "local_mtime": str(sums["mtime"]),
            "local_ctime": str(sums["mtime"]),
        }
        if rapid:
            form["content-md5"] = sums["content"]
            form["slice-md5"] = sums["slice"]
        body = self.with_auth(lambda token: self.post_form(token, "precreate", form))
        try:
            r = json.loads(body)
        except Exception:
            raise RuntimeError("precreate 返回异常: %s" % truncate(body))
        if not r.get("uploadid") and r.get("return_type") != 2:
            raise RuntimeError("precreate 返回异常: %s" % truncate(body))
        return r

    def locate_upload(self, remote, upload_id):
        def do(token):
            q = urllib.parse.urlencode({
                "method": "locateupload", "appid": "250528", "access_token": token,
                "path": remote, "uploadid": upload_id, "upload_version": "2.0",
            })
            return self.get_api("https://d.pcs.baidu.com/rest/2.0/pcs/file?" + q)
        body = self.with_auth(do)
        try:
            r = json.loads(body)
        except Exception:
            raise RuntimeError("locateupload 返回异常: %s" % truncate(body))
        seen, hosts = set(), []

        def add(raw):
            raw = (raw or "").strip()
            if not raw:
                return
            if not raw.startswith("http"):
                raw = "https://" + raw
            u = urllib.parse.urlparse(raw)
            if not u.hostname:
                return
            scheme = "https" if u.scheme == "http" else (u.scheme or "https")
            h = "%s://%s" % (scheme, u.hostname)
            if h not in seen:
                seen.add(h)
                hosts.append(h)

        for s in r.get("servers") or []:
            add(s.get("server"))
        add(r.get("host"))
        for s in r.get("bak_servers") or []:
            add(s.get("server"))
        return hosts or [FIXED_HOST]

    def post_slice(self, host, remote, upload_id, seq, src, progress, cancel=None, deadline=None, stat=None):
        local, offset, n = src
        q = urllib.parse.urlencode({
            "method": "upload", "access_token": self.cfg["access_token"],
            "type": "tmpfile", "path": remote, "uploadid": upload_id, "partseq": str(seq),
        })
        boundary = "----baidu%s" % hashlib.md5(os.urandom(8)).hexdigest()
        head = ("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"file\"\r\n"
                "Content-Type: application/octet-stream\r\n\r\n" % boundary).encode()
        tail = ("\r\n--%s--\r\n" % boundary).encode()
        path = "/rest/2.0/pcs/superfile2?" + q
        u = urllib.parse.urlparse(host)
        try:
            body = SliceBody(local, offset, n, head, tail, progress, cancel, deadline)
        except OSError as e:
            raise LocalFileError("打开本地文件失败: %s" % e)  # 本地问题, 与线路无关
        conn = None
        ok = False
        try:
            # 直接用 http.client: 这样 guard 线程能在 cancel 时关掉 socket, 卡住的 connect 之后的 send/recv 会立刻断开。
            # 连接/握手阶段的超时用 nodata_timeout (默认 6 秒), 连上之后 socket 超时改回 -timeout。
            ext = bool(stat and stat.get("ext"))  # 这次尝试是否 "时限自动调大"; 没调大的用 -timeout / -nodata-timeout (以前的逻辑)
            ref = (stat or {}).get("ref", 0.0)
            connect_to = self.attempt_nodata(n, ext, ref) or self.attempt_timeout(n, ext, ref)
            conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=connect_to,
                                               context=ssl.create_default_context())
            if cancel is not None:
                cancel.attach(conn)
            conn.connect()
            if conn.sock is not None:
                conn.sock.settimeout(self.attempt_timeout(n, ext, ref))
            conn.request("POST", path, body=body, headers={
                "User-Agent": UA,
                "Content-Type": "multipart/form-data; boundary=%s" % boundary,
                "Content-Length": str(body.length),
            })
            r = conn.getresponse()
            status, resp = r.status, r.read()
            if status >= 400 and not resp:
                raise RuntimeError("HTTP %d 空响应" % status)
            code, parsed = parse_api_code(resp)
            if not parsed:
                raise RuntimeError("百度接口返回无法解析: HTTP %d %s" % (status, truncate(resp)))
            if code != 0:
                raise ApiError(code, resp.decode("utf-8", "replace"))
            ok = True
            return resp
        except Exception as e:
            # socket 被 cancel 强行关掉时会冒出各种奇怪的异常, 统一还原成 "被中断" 的超时
            if cancel is not None and cancel.is_set() and not isinstance(e, (TimeoutError, ApiError)):
                raise TimeoutError(cancel.reason or "分片尝试被中断")
            raise
        finally:
            body.close()
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            if stat is not None:
                stat["sent"] = body.sent  # 本次尝试已发出的字节数: 0 说明根本没连上, >0 说明连上了但没传完
            if not ok and body.sent and progress:
                progress(-body.sent)  # 失败: 回滚这次尝试已计入的字节, 重试时不会重复统计

    def upload_slice(self, remote, upload_id, seq, src, progress, hosts, hosts_cb=None, report=None,
                     lg=None, on_retry=None, total=0, tag="", inflight=None, on_round=None, on_hedge=None,
                     on_wait=None, on_partial=None, start_hosts=None):
        """上传一个分片。每一轮 (一次尝试) 可以同时走多条线路竞速 (SliceRace), 谁先成功谁赢, 其余立刻中断。
        什么时候并发:
          - 重试时 (第 2 轮起): 当前线路 + 阶梯里的 c10 c9 c8 ... 共 race_width 条一起上
          - 总速度偏低 (相对网速上限) 时: 本分片速度太慢就追加新线路 (同一分片并发重试), 最多 race_width 条
          - 智能择优的测速分片在总速度偏低时由调用方给 start_hosts (多条线路并发测速)
        线路切换规则 (未开 -rotatehost 时, 主线路):
          - 连续 conn_switch 次连不上 (一个字节都没发出去就失败, 或连续 nodata 秒没有新数据) -> 换线路
          - 连续 slow_switch 次太慢 (发出了数据但超过时限没传完) -> 换线路
          换线顺序: c10 -> c9 -> c8 ... -> c2 -> c -> d -> c10 ...
          接口返回 errno 说明线路是通的, 不计入这两个连续计数。
        线路冷却 (所有模式都生效, 在 SliceRace 里逐条线路统计):
          只有 "完全连不上" (一个字节都没发出去 / nodata 秒无任何新数据) 才计入冷却;
          速度低 (有速度但超时限)、传到一半断开、接口报错、本地文件错误、竞速输掉被取消都不冷却。"""
        hosts = hosts or [self.first_host()]
        idx = 0  # 仅 -rotatehost 模式使用
        host = (start_hosts or hosts)[0]
        last = None
        conn_fail = slow_fail = 0
        lad = {"k": 0}  # 这个分片自己的阶梯位置
        n = src[2]
        label = "分片 %d/%d" % (seq + 1, total) if total else "分片 %d" % (seq + 1)
        agg = SliceProgress(progress)  # 并发上传同一分片时只计最快那一路的字节
        width = max(1, self.race_width)
        for i in range(SLICE_RETRY):
            if i > 0 and isinstance(last, ApiError) and last.code in EXPIRED_CODES:
                self.ensure_token(True)
            else:
                self.ensure_token(False)
            if self.rotate_host:
                # 轮换模式: 跳过冷却中的线路 (全都在冷却就硬着头皮用当前这条)
                for _ in range(len(hosts)):
                    host = hosts[idx % len(hosts)]
                    if not self.health.is_dead(host):
                        break
                    idx += 1
                else:
                    host = hosts[idx % len(hosts)]
            elif self.health.is_dead(host):
                # 这条线路已经被别的分片判定冷却了, 不再等自己连续失败, 直接换
                old = host
                got = ladder_take(lad, self.ladder_top, 1, {old} | self.health.dead_set())
                host = got[0] if got else old
                conn_fail = slow_fail = 0
                if lg:
                    lg("%s 线路 %s 冷却中, 直接换到 %s" % (label, short_host(old), short_host(host)))

            # 本轮用哪些线路
            round_hosts = list(start_hosts) if (i == 0 and start_hosts) else [host]
            if i > 0 and width > 1:
                avoid = set(round_hosts) | self.health.dead_set()
                if self.rotate_host:
                    extra = []
                    for j in range(1, len(hosts)):
                        h = hosts[(idx + j) % len(hosts)]
                        if h not in avoid and h not in extra:
                            extra.append(h)
                        if len(extra) >= width - 1:
                            break
                else:
                    extra = ladder_take(lad, self.ladder_top, width - 1, avoid)  # c10 c9 c8 ...
                round_hosts += extra
            limit = self.slice_timeout  # 没自动调大的尝试就是这个时限; 每次尝试有 ext_prob 概率自动调大 (见 roll_extension)
            plain_next = False
            rerolls = 0
            while True:
                if lg:
                    lg("%s 开始 %s 线路 %s%s 第 %d/%d 次%s%s%s" % (
                        label, convert_size(n, 2), "+".join(short_host(h) for h in round_hosts),
                        (" (%s)" % tag) if tag and i == 0 else "", i + 1, SLICE_RETRY,
                        (" 时限 %ds" % int(limit)) if limit else "",
                        (" (%d%% 概率自动调大)" % int(round(self.ext_prob * 100))) if (limit and not plain_next and self.ext_prob > 0)
                        else (" (这次不自动调大)" if plain_next else ""),
                        " [%d 条线路并发, 先传完的赢]" % len(round_hosts) if len(round_hosts) > 1 else ""))
                if on_round:
                    on_round(round_hosts, i)

                race = SliceRace(self, remote, upload_id, seq, src, agg, inflight, limit, report, i, on_partial, lg, label,
                                 force_plain=plain_next)
                hedge_fn = None
                if width > 1:
                    pool = hosts if self.rotate_host else None
                    hedge_fn = lambda r, lad=lad, pool=pool: self._hedge_host(r, lad, pool)
                race.run(round_hosts, hedge_fn, on_hedge)
                rr = race.rerolled
                if race.winner is None and rr is not None and rerolls < MAX_REROLL:
                    # 被立刻换线路重试: 不算失败 (不动冷却/连续计数, 不等待), 马上换线路开下一轮, 这一轮不自动调大时限
                    rerolls += 1
                    plain_next = True
                    host = rr["host"]
                    round_hosts = [host]
                    continue
                break

            w = race.winner
            if w is not None:
                r = w["res"]
                md5 = ""
                try:
                    md5 = json.loads(r["body"]).get("md5") or ""
                except Exception:
                    pass
                self.note_success()
                if lg:
                    lg("%s 完成 %s 用时 %.1fs 速度 %s/s 线路 %s%s" % (
                        label, convert_size(n, 2), r["el"], convert_size(n / max(r["el"], 1e-3), 2),
                        short_host(w["host"]), " (重试 %d 次后成功)" % i if i else ""))
                return md5 or slice_md5(*src)

            # 这一轮所有线路都失败了 (线路冷却/智能择优的上报已经在 SliceRace 里逐条做过了)
            fails = [it for it in race.items if it["res"] is not None and not it["res"]["ok"] and not it["res"].get("lost")]
            errs = [it["res"]["err"] for it in fails]
            if errs:
                last = (next((x for x in errs if isinstance(x, ApiError) and x.code in EXPIRED_CODES), None)
                        or next((x for x in errs if isinstance(x, ApiError)), None) or errs[0])
            else:
                last = RuntimeError("本轮没有任何线路返回结果")
            for x in errs:
                if isinstance(x, ApiError) and (x.code in (400, 413, 31024, 31364) or (self.norefresh and x.code in EXPIRED_CODES)):
                    if lg:
                        lg("%s 失败 (不可重试): %s" % (label, err_text(x)))
                    raise x

            # 更新连续计数: 接口报错 (线路是通的) 清零; 有线路只是慢 -> 算太慢; 否则算连不上; 只有本地错误不动
            classes = {it["res"]["cls"] for it in fails} or {"conn"}
            timed_out = any(it["res"]["timed_out"] for it in fails)
            if "api" in classes:
                round_cls = "api"
                conn_fail = slow_fail = 0
            elif "slow" in classes:
                round_cls = "slow"
                slow_fail += 1
                conn_fail = 0
            elif "conn" in classes:
                round_cls = "conn"
                conn_fail += 1
                slow_fail = 0
            else:
                round_cls = "local"

            def brief(it):
                r = it["res"]
                cnt = ""
                if r["cls"] == "slow" and round_cls == "slow":
                    cnt = " %d/%d" % (slow_fail, self.slow_switch)
                elif r["cls"] == "conn" and round_cls == "conn":
                    cnt = " %d/%d" % (conn_fail, self.conn_switch)
                return "线路 %s %s%s%s [用时 %.1fs, 已发 %s]: %s" % (
                    short_host(it["host"]), r["label"], cnt, " 计入冷却" if r["down"] else "",
                    r["el"], convert_size(r["sent"], 2), err_text(r["err"]))

            nxt = host
            why = ""
            if self.rotate_host:
                # -rotatehost: 保持原来的逐次轮换
                if timed_out and hosts_cb:
                    hosts = hosts_cb() or hosts
                    idx = (hosts.index(host) + 1) % len(hosts) if host in hosts else 0
                else:
                    idx += 1
                for _ in range(len(hosts)):  # 跳过冷却中的线路
                    if not self.health.is_dead(hosts[idx % len(hosts)]):
                        break
                    idx += 1
                nxt = hosts[idx % len(hosts)]
                why = "轮换"
            else:
                if self.health.is_dead(host):
                    why = "线路进入冷却"
                elif conn_fail >= self.conn_switch:
                    why = "连续 %d 次连不上" % conn_fail
                elif slow_fail >= self.slow_switch:
                    why = "连续 %d 次上传太慢" % slow_fail
                if why:
                    got = ladder_take(lad, self.ladder_top, 1, {host} | self.health.dead_set())
                    if got:
                        nxt = got[0]
                    conn_fail = slow_fail = 0

            last_try = (i == SLICE_RETRY - 1)
            if on_retry and not last_try:
                on_retry()
            if not last_try:
                self.note_retry()  # 所有分片连续重试总数超过阈值 -> 启用智能择优
            wait = min(10, (i + 1) * 2)
            detail = " ; ".join(brief(it) for it in fails) or "无结果"
            el_max = max([it["res"]["el"] for it in fails] or [0.0])
            if lg:
                if last_try:
                    lg("%s 第 %d/%d 次失败: %s | 已用完重试次数, 放弃" % (label, i + 1, SLICE_RETRY, detail))
                else:
                    lg("%s 第 %d/%d 次失败: %s%s | %d 秒后重试" % (
                        label, i + 1, SLICE_RETRY, detail,
                        (" | %s, 主线路 %s -> %s" % (why, short_host(host), short_host(nxt))) if nxt != host else "",
                        wait))
            elif nxt != host:
                print("分片 %d %s, 第 %d/%d 次, 换线路 %s -> %s" % (
                    seq, why or round_cls, i + 1, SLICE_RETRY, short_host(host), short_host(nxt)))
            host = nxt
            if not last_try:
                if on_wait:
                    on_wait(el_max)
                time.sleep(wait)
        raise last

    def create(self, remote, upload_id, sums, policy, block_md5):
        self.with_auth(lambda token: self.post_form(token, "create", {
            "path": remote,
            "size": str(sums["size"]),
            "isdir": "0",
            "uploadid": upload_id,
            "block_list": json.dumps(block_md5),
            "rtype": policy_rtype(policy),
            "local_mtime": str(sums["mtime"]),
        }))

    def verify_remote(self, fid, remote, expect):
        directory, name = posixpath.dirname(remote), posixpath.basename(remote)
        print("[%s] 校验目标目录 %s: 同名 %s, 期望大小 %s" % (fid, directory, name, convert_size(expect, 2)))
        last = None
        for i in range(5):
            if i:
                time.sleep(2)
                vlog(fid, "校验重试 %d/5 ..." % (i + 1))
            try:
                listing = self.list_dir(directory)
            except Exception as e:
                last = e
                vlog(fid, "读取目录失败: %s" % err_text(e))
                continue
            for e in listing:
                if e.get("server_filename") != name or int(e.get("isdir") or 0) == 1:
                    continue
                size = int(e.get("size") or 0)
                if size == expect:
                    print("[%s] 校验通过: %s 存在, 大小 %s" % (fid, remote, convert_size(size, 2)))
                    return
                raise RuntimeError("校验失败: %s 同名但大小不一致, 网盘 %s, 本地 %s" % (
                    remote, convert_size(size, 2), convert_size(expect, 2)))
            last = RuntimeError("校验失败: 目标目录 %s 没有同名文件 %s" % (directory, name))
        raise last

    def upload_blocks(self, fid, local, remote, upload_id, sums, need, policy):
        blocks = list(sums["blocks"])
        total_slices = len(blocks)
        if not need:
            need = list(range(len(blocks)))
        need = [x for x in need if 0 <= x < len(blocks)]
        size = sums["size"]
        block = sums["block"]
        self.cur_block = block
        host_lock = threading.Lock()
        host_list = [self.line_host]
        host_at = 0.0
        done_seqs = set()
        st_lock = threading.Lock()
        state = {"active": 0, "done": 0, "retries": 0}
        meter = Meter()
        todo_bytes = sum(min(block, max(0, size - s * block)) for s in need)
        pre_done = size - todo_bytes  # 秒传/断点续传时已经在网盘上的字节
        start = time.time()
        lm = self.lines  # 线路管理 (全局观择优)
        confirmed = [0]  # 已上传大小: 只有分片上传成功才累加, 不按网速累加
        remain_n = [len(need)]
        G_REMAIN.add(len(need))
        lg = (lambda m: log(fid, m)) if VERBOSE else None

        if VERBOSE:
            log(fid, "开始分片上传: 共 %d 片, 需上传 %d 片 (%s), 并发 %d, 分片大小 %s, uploadid=%s" % (
                total_slices, len(need), convert_size(todo_bytes, 2), self.parallel, convert_size(block, 2), upload_id))

        def progress(n):
            meter.add(n)
            G_METER.add(n)

        def on_retry():
            with st_lock:
                state["retries"] += 1

        # -v: 每个正在上传的分片单独计时/计字节, 供每 3 秒打印实时速度
        live_lock = threading.Lock()
        live = {}
        inflight = Inflight()

        def hosts_label(hs):
            return "+".join(short_host(h) for h in hs)

        def slice_add(seq, n):
            meter.add(n)
            G_METER.add(n)
            with live_lock:
                st = live.get(seq)
                if st is None or st["waiting"]:
                    return
                if n < 0:
                    st["sent"] = max(0, st["sent"] + n)
                    st["samples"].clear()
                    st["samples"].append((time.time(), st["sent"]))
                else:
                    st["sent"] += n

        def slice_begin(seq, hs, attempt, nbytes):
            now = time.time()
            with live_lock:
                live[seq] = {
                    "host": hosts_label(hs),
                    "attempt": attempt,
                    "size": nbytes,
                    "sent": 0,
                    "t0": now,
                    "last_el": 0.0,
                    "samples": collections.deque([(now, 0)]),
                    "waiting": False,
                }

        def slice_hosts(seq, hs):
            with live_lock:
                st = live.get(seq)
                if st and not st["waiting"]:
                    st["host"] = hosts_label(hs)

        def slice_wait(seq, elapsed):
            with live_lock:
                st = live.get(seq)
                if st and not st["waiting"]:
                    st["waiting"] = True
                    st["last_el"] = elapsed
                    st["attempt"] += 1

        def slice_end(seq):
            with live_lock:
                live.pop(seq, None)

        def sample_live(now):
            rows = []
            with live_lock:
                for seq, st in live.items():
                    spd_s = 0.0
                    if not st["waiting"]:
                        st["samples"].append((now, st["sent"]))
                        while len(st["samples"]) > 2 and st["samples"][1][0] <= now - SPEED_WINDOW:
                            st["samples"].popleft()
                        t0s, b0 = st["samples"][0]
                        dt = now - t0s
                        if dt >= 0.3:
                            spd_s = max(0.0, (st["sent"] - b0) / dt)
                    rows.append((seq, st["host"], st["attempt"], st["sent"], st["size"],
                                 spd_s, now - st["t0"], st["last_el"], st["waiting"]))
            rows.sort(key=lambda r: r[0])
            return rows

        def pick_host(seq, force=False):
            nonlocal host_list, host_at
            if not self.rotate_host and not force:
                return [self.first_host()]  # 指定了多条线路就每个分片随机选一条
            with host_lock:
                if time.time() - host_at > 30 or not host_list or host_at == 0:
                    try:
                        fresh = self.locate_upload(remote, upload_id)
                        if fresh:
                            host_list = fresh
                            host_at = time.time()
                            print("[%s] 上传服务器列表: %s" % (fid, ", ".join(fresh)))
                    except Exception:
                        pass
                n = len(host_list)
                return [host_list[(seq + i) % n] for i in range(n)] or [self.line_host]

        def learn_hosts():
            if lm:
                try:
                    hs = self.locate_upload(remote, upload_id)
                    lm.add_hosts(hs)
                    vlog(fid, "locateupload 返回线路: %s" % ", ".join(short_host(h) for h in hs))
                except Exception as e:
                    vlog(fid, "locateupload 失败: %s" % err_text(e))

        learn_lock = threading.Lock()
        learned = [False]

        def ensure_learned():
            # 智能择优可能在上传中途才被启用 (指定 -host 时), 这时再向服务器要一次线路列表
            if lm is None or learned[0]:
                return
            with learn_lock:
                if learned[0]:
                    return
                learned[0] = True
            learn_hosts()

        def run_phase(seqs):
            stop = threading.Event()
            err = [None]

            def worker(seq):
                if stop.is_set():
                    return
                if not self.gate.acquire(stop):  # 总并发闸门: 速度很低时并发上限会被自动调小, 新分片在这里排队
                    return
                off = seq * block
                n = min(block, max(0, size - off))
                src = (local, off, n)
                with st_lock:
                    state["active"] += 1
                G_ACTIVE.add(1)

                def progress_one(nbytes, seq=seq):
                    if VERBOSE:
                        slice_add(seq, nbytes)
                    else:
                        progress(nbytes)

                def began(hs, attempt, seq=seq, nbytes=n):
                    if VERBOSE:
                        slice_begin(seq, hs, attempt, nbytes)

                def hedged(hs, seq=seq):
                    if VERBOSE:
                        slice_hosts(seq, hs)

                def waited(elapsed, seq=seq):
                    if VERBOSE:
                        slice_wait(seq, elapsed)

                hooks = {"inflight": inflight, "on_round": began, "on_hedge": hedged, "on_wait": waited}
                try:
                    if lm is not None:
                        ensure_learned()
                        host = lm.assign()  # 线路择优: 测试阶段均匀分摊, 之后按各线路的目标并发补缺口
                        try:
                            md5 = self.upload_slice(
                                remote, upload_id, seq, src, progress_one, [host],
                                lg=lg, on_retry=on_retry, total=total_slices,
                                tag="线路 %s" % short_host(host), **hooks)
                        finally:
                            lm.unassign(host)
                    else:
                        md5 = self.upload_slice(remote, upload_id, seq, src, progress_one, pick_host(seq),
                                                hosts_cb=lambda: pick_host(seq, True),
                                                lg=lg, on_retry=on_retry, total=total_slices, **hooks)
                except Exception as e:
                    if err[0] is None:
                        err[0] = RuntimeError("分片 %d 上传失败: %s" % (seq, e))
                        stop.set()
                    return
                finally:
                    G_ACTIVE.add(-1)
                    self.gate.release()
                    if VERBOSE:
                        slice_end(seq)
                    with st_lock:
                        state["active"] -= 1
                blocks[seq] = md5
                with st_lock:
                    done_seqs.add(seq)
                    state["done"] += 1
                    confirmed[0] += n  # 分片上传成功才累加已上传大小
                    remain_n[0] -= 1
                G_DONE.add(n)
                G_REMAIN.add(-1)

            with ThreadPoolExecutor(max_workers=self.parallel) as pool:
                futs = [pool.submit(worker, x) for x in seqs]
                for fut in as_completed(futs):
                    fut.result()
            return err[0]

        pstop = threading.Event()

        def printer():
            # 每秒采样一次算实时速度.
            # -v: 每 3 秒打印所有正在上传的分片, 每 20 秒打印一行文件总进度.
            # 普通模式每秒刷新 \r 行.
            tick = 0
            while not pstop.wait(1):
                spd = meter.rate()
                tick += 1
                now = time.time()
                if VERBOSE:
                    rows = sample_live(now)
                    if tick % 3 == 0:
                        lines = []
                        for seq, host, attempt, sent_b, sl_size, sspd, el, last_el, waiting in rows:
                            label = "分片 %d/%d" % (seq + 1, total_slices)
                            if waiting:
                                lines.append("%s 等待重试 重试 %d 次 上次用时 %s 线路 %s" % (
                                    label, attempt, fmt_elapsed(last_el), host))
                            else:
                                lines.append("%s 实时 %s/s 重试 %d 次 本次用时 %s 线路 %s 已传 %s/%s" % (
                                    label, convert_size(sspd, 2), attempt, fmt_elapsed(el), host,
                                    convert_size(max(sent_b, 0), 2), convert_size(sl_size, 2)))
                        log_lines(fid, lines)
                    if tick % 20 == 0:
                        sent = min(size, pre_done + confirmed[0])
                        with st_lock:
                            act, dn, rt = state["active"], state["done"], state["retries"]
                        avg = confirmed[0] / max(now - start, 1e-3)
                        remain = size - sent
                        eta = fmt_elapsed(remain / spd) if spd > 1024 else "--"
                        cap_txt = (" 最高网速 %s/s" % convert_size(self.netmon.best(), 2)) if self.netmon.best() > 0 else ""
                        if lm is not None:
                            cap_txt += " [%s]" % lm.status()
                        if self.gate.limit < self.gate.max:
                            cap_txt += " 并发上限 %d/%d (速度很低已自动调小)" % (self.gate.limit, self.gate.max)
                        log(fid, "↑ %s/%s (%.1f%%) 实时 %s/s 平均 %s/s 活跃 %d 片 完成 %d/%d 重试 %d 次 用时 %s ETA %s%s" % (
                            convert_size(sent, 2), convert_size(size, 2), sent * 100.0 / size if size else 100.0,
                            convert_size(spd, 2), convert_size(avg, 2), act, dn, len(need), rt,
                            fmt_elapsed(now - start), eta, cap_txt))
                else:
                    sent = min(size, pre_done + confirmed[0])
                    sys.stdout.write("\r[%s] ↑ %s/%s %s/s in %s ............" % (
                        fid, convert_size(sent, 2), convert_size(size, 2),
                        convert_size(spd, 2), fmt_elapsed(now - start)))
                    sys.stdout.flush()

        def guard():
            while not pstop.wait(1):
                inflight.poll(self.attempt_timeout if self.slice_timeout else None, self.attempt_nodata if self.nodata_timeout else None,
                              None, lambda m: log(fid, m), total_slices)

        t = threading.Thread(target=printer, daemon=True)
        g = threading.Thread(target=guard, daemon=True)
        g.start()
        if VERBOSE or not QUIET:
            t.start()

        # 线路择优从一开始就开 (指定 -host 时只在指定的线路里择优)
        if lm is not None:
            ensure_learned()
        try:
            err = run_phase(need)
        finally:
            G_REMAIN.add(-remain_n[0])  # 没传完的分片 (失败退出) 不再算 "剩余"
            remain_n[0] = 0

        pstop.set()
        elapsed = time.time() - start
        avg = confirmed[0] / max(elapsed, 1e-3)  # 平均速度按已上传成功的字节算
        g.join(timeout=1.5)
        if t.ident is not None:
            t.join(timeout=1.5)
        if VERBOSE:
            with st_lock:
                dn, rt = state["done"], state["retries"]
            log(fid, "分片阶段%s: 完成 %d/%d 片, 重试 %d 次, 用时 %s, 平均 %s/s" % (
                "失败" if err else "结束", dn, len(need), rt, fmt_elapsed(elapsed), convert_size(avg, 2)))
        elif not QUIET:
            uploaded = size if err is None else min(size, pre_done + confirmed[0])
            sys.stdout.write("\r[%s] ↑ %s/%s 平均 %s/s in %s ............\n" % (
                fid, convert_size(uploaded, 2), convert_size(size, 2),
                convert_size(avg, 2), fmt_elapsed(elapsed)))
        if err:
            raise err
        vlog(fid, "调用 create 合并分片 ...")
        self.create(remote, upload_id, sums, policy, blocks)
        vlog(fid, "create 完成")

    def upload(self, fid, local, remote, policy, rapid, scan_md5):
        print("[%s] 准备上传: %s" % (fid, local))
        try:
            st = os.stat(local)
        except OSError as e:
            print("[%s] 文件不可读, 错误信息: %s, 跳过..." % (fid, e))
            raise
        size = st.st_size
        if size > MAX_SIZE:
            print("[%s] 文件大小超过128G, 无法上传, 跳过..." % fid)
            raise RuntimeError("文件 %s 大小超过128G" % local)
        if size >= RECOMMENDED:
            print("[%s] 文件超过32GB, 上传有可能失败, 建议分割文件..." % fid)

        block = block_size_of(size)
        if block > MIN_BLOCK and block_count(size, block) <= MAX_SLICES and block not in (MID_BLOCK, MAX_BLOCK):
            print("[%s] 单文件最多 %d 个分片, 分片大小调整为 %s (共 %d 片)" % (
                fid, MAX_SLICES, convert_size(block, 2), block_count(size, block)))
        vlog(fid, "本地文件 %s, 大小 %s, mtime %s, 分片大小 %s, 共 %d 片, 目标 %s, 策略 %s, 秒传 %s" % (
            local, convert_size(size, 2), time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
            convert_size(block, 2), block_count(size, block), remote, policy, "是" if rapid else "否"))
        try:
            state, remote_size = self.check_exist(remote)
        except ApiError as e:
            vlog(fid, "检查目标是否存在失败 (按不存在处理): %s" % err_text(e))
            state, remote_size = "none", 0
        vlog(fid, "目标检查结果: %s%s" % (state, (", 网盘大小 %s" % convert_size(remote_size, 2)) if state == "file" else ""))
        if state == "dir":
            raise RuntimeError("保存路径不可以覆盖目录")
        if state == "file":
            if policy == SKIP:
                print("[%s] 目标文件, %s, 已存在, 跳过..." % (fid, remote))
                return 0, True
            if same_size_policy(policy) and remote_size == size:
                print("[%s] 目标文件 %s 同名且大小相同 (%s), 跳过..." % (fid, remote, convert_size(size, 2)))
                return 0, True
            if same_size_policy(policy) and remote_size != size:
                print("[%s] 目标文件 %s 同名但大小不同, 网盘 %s, 本地 %s, 覆盖上传" % (
                    fid, remote, convert_size(remote_size, 2), convert_size(size, 2)))

        if not scan_md5:
            rapid = False
        if scan_md5:
            print("[%s] 开始计算文件元信息, 请稍候..." % fid)
            print("[%s] 开始计算文件分块md5, 请稍候..." % fid)
            t_scan = time.time()
            sums = sum_file(local, block, True, fid)
            vlog(fid, "MD5 扫描完成, 用时 %s, content-md5=%s, 分块数 %d" % (
                fmt_elapsed(time.time() - t_scan), sums["content"], len(sums["blocks"])))
            if state == "none":
                try:
                    again, _ = self.check_exist(remote, sums["content"])
                except ApiError:
                    again = "none"
                if again == "same" and policy != OVERWRITE:
                    print("[%s] 目标文件, %s, 已存在, 跳过..." % (fid, remote))
                    return 0, True
        else:
            print("[%s] 已跳过 MD5 预扫描，直接上传" % fid)
            sums = sums_no_scan(size, st.st_mtime, block)

        self.mkdirp(remote)
        vlog(fid, "目录已就绪, 调用 precreate ...")
        try:
            pre = self.precreate(remote, sums, policy, rapid)
        except ApiError as e:
            if e.code in (114514, 31061, -8) and policy == SKIP:
                print("[%s] %s 目标已存在, 跳过" % (fid, remote))
                return 0, True
            raise
        if pre.get("return_type") == 2:
            print("[%s] 秒传成功, 保存到网盘路径: %s" % (fid, remote))
            self.verify_remote(fid, remote, sums["size"])
            print()
            return sums["size"], False
        vlog(fid, "precreate 返回: uploadid=%s, return_type=%s, 需要上传的分片: %s" % (
            pre.get("uploadid"), pre.get("return_type"),
            pre.get("block_list") if pre.get("block_list") is not None else "全部"))

        print("[%s] 开始上传文件...\n" % fid)
        need = pre.get("block_list") or []
        if not scan_md5:
            need = []
        self.upload_blocks(fid, local, remote, pre["uploadid"], sums, need, policy)
        self.verify_remote(fid, remote, sums["size"])
        print("[%s] 上传文件成功, 保存到网盘路径: %s" % (fid, remote))
        return sums["size"], False


def read_slice(local, seq, block, size):
    offset = seq * block
    n = min(block, max(0, size - offset))
    with open(local, "rb") as f:
        f.seek(offset)
        data = f.read(n)
    if len(data) != n:
        raise RuntimeError("读取分片 %d 失败" % seq)
    return data


def sums_no_scan(size, mtime, block):
    n = block_count(size, block)
    blocks = [hashlib.md5(("block:%d" % i).encode()).hexdigest() for i in range(n)]
    if size == 0:
        blocks = [EMPTY_MD5]
    return {"size": size, "content": "", "slice": "", "blocks": blocks, "block": block, "mtime": int(mtime)}


def sum_file(local, block, with_content, fid):
    st = os.stat(local)
    sums = {"size": st.st_size, "content": "", "slice": "", "blocks": [], "block": block, "mtime": int(st.st_mtime)}
    if st.st_size == 0:
        sums["blocks"] = [EMPTY_MD5]
        if with_content:
            sums["content"] = sums["slice"] = EMPTY_MD5
        return sums
    content = hashlib.md5()
    slice_hash = hashlib.md5()
    block_hash = hashlib.md5()
    filled = in_block = read = 0
    last = start = time.time()
    last_read = 0
    show = bool(fid) and (VERBOSE or not QUIET)
    with open(local, "rb") as f:
        while True:
            buf = f.read(MB)
            if not buf:
                break
            read += len(buf)
            if with_content:
                content.update(buf)
            off = 0
            while off < len(buf):
                take = min(len(buf) - off, block - in_block)
                block_hash.update(buf[off:off + take])
                if with_content and filled < SLICE_MD5:
                    m = min(take, SLICE_MD5 - filled)
                    slice_hash.update(buf[off:off + m])
                    filled += m
                in_block += take
                off += take
                if in_block == block:
                    sums["blocks"].append(block_hash.hexdigest())
                    block_hash = hashlib.md5()
                    in_block = 0
            now = time.time()
            if show and now - last >= 3:
                speed = int((read - last_read) / max(now - last, 0.001))  # 区间速度, 而不是从头平均
                if VERBOSE:
                    log(fid, "扫描 MD5 %s/%s (%.1f%%) 实时 %s/s" % (
                        convert_size(read, 2), convert_size(st.st_size, 2), read * 100.0 / st.st_size,
                        convert_size(speed, 2)))
                else:
                    sys.stdout.write("\r[%s] 扫描 MD5 %s/%s %s/s" % (
                        fid, convert_size(read, 2), convert_size(st.st_size, 2), convert_size(speed, 2)))
                    sys.stdout.flush()
                last, last_read = now, read
    if in_block:
        sums["blocks"].append(block_hash.hexdigest())
    if with_content:
        sums["content"] = sums["md5"] = content.hexdigest()
        sums["slice"] = sums["content"] if st.st_size <= SLICE_MD5 else slice_hash.hexdigest()
    if show and not VERBOSE:
        print("\r[%s] 扫描 MD5 %s/%s 完成" % (fid, convert_size(st.st_size, 2), convert_size(st.st_size, 2)))
    return sums


def bool_arg(v):
    if str(v).lower() in ("1", "true", "yes", "on"):
        return True
    if str(v).lower() in ("0", "false", "no", "off"):
        return False
    raise argparse.ArgumentTypeError(v)


DIR_HELP_NOTE = "目录默认跳过，加 -R 才进入目录"

DURATIONS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "M": 2592000, "y": 31536000}


def parse_size(s):
    """rclone 风格: 12345 默认 KiB; 支持 b k M G T P, 可带 i/iB, 全按 1024。"""
    m = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([bkmgtpBKMGTP]?)(?:[iI]?[bB])?\s*", str(s))
    if not m:
        raise ValueError("无法解析大小: %r (例: 100k 10M 1G 500b)" % s)
    unit = (m.group(2) or "k").lower()
    mult = {"b": 1, "k": KB, "m": MB, "g": GB, "t": GB * KB, "p": GB * MB}[unit]
    return int(float(m.group(1)) * mult)


def parse_cutoff(s, now):
    """返回时间戳。'1h30m' / '7d' / '2w' => now-相对时间; '2024-01-02' 等 => 绝对时间。"""
    s = str(s).strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).timestamp()
        except ValueError:
            pass
    tokens = re.findall(r"([0-9]+(?:\.[0-9]+)?)(ms|s|m|h|d|w|M|y)", s)
    if not tokens or "".join(a + b for a, b in tokens) != s:
        raise ValueError("无法解析时间: %r (例: 30m 12h 7d 2w 6M 1y 1h30m 2024-01-31)" % s)
    return now - sum(float(a) * DURATIONS[b] for a, b in tokens)


def _glob_body(p):
    out, i, n = [], 0, len(p)
    while i < n:
        c = p[i]
        if c == "\\" and i + 1 < n:
            out.append(re.escape(p[i + 1]))
            i += 2
        elif c == "*":
            if p.startswith("**/", i):
                out.append("(?:.*/)?")
                i += 3
            elif p.startswith("**", i):
                out.append(".*")
                i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = i + 1
            if j < n and p[j] in "!^":
                j += 1
            if j < n and p[j] == "]":
                j += 1
            while j < n and p[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(c))
                i += 1
            else:
                cls = p[i + 1:j]
                neg = cls[:1] in ("!", "^")
                if neg:
                    cls = cls[1:]
                cls = cls.replace("\\", "\\\\").replace("[", "\\[")
                out.append("[" + ("^" if neg else "") + cls + "]")
                i = j + 1
        elif c == "{":
            if p.startswith("{{", i):
                j = p.find("}}", i + 2)
                if j >= 0:
                    out.append("(?:" + p[i + 2:j] + ")")
                    i = j + 2
                    continue
            depth, j, cur, parts = 1, i + 1, i + 1, []
            while j < n and depth:
                ch = p[j]
                if ch == "\\":
                    j += 2
                    continue
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                elif ch == "," and depth == 1:
                    parts.append(p[cur:j])
                    cur = j + 1
                j += 1
            if depth:
                out.append(re.escape(c))
                i += 1
            else:
                parts.append(p[cur:j - 1])
                out.append("(?:" + "|".join(_glob_body(x) for x in parts) + ")")
                i = j
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out)


def glob_to_regex(pat, ignore_case=False):
    anchored = pat.startswith("/")
    if anchored:
        pat = pat[1:]
    prefix = "^" if anchored else "(?:^|/)"
    return re.compile(prefix + _glob_body(pat) + "$", re.I if ignore_case else 0)


class Rule:
    def __init__(self, include, pattern, ignore_case):
        self.include = include
        self.pattern = pattern
        self.re = glob_to_regex(pattern, ignore_case)
        self.dir_only = pattern.endswith("/")
        dp = None
        if pattern.endswith("/"):
            dp = pattern
        elif pattern.endswith("/**"):
            dp = pattern[:-3] + "/"
        self.dir_re = glob_to_regex(dp, ignore_case) if dp else None

    def text(self):
        return ("+ " if self.include else "- ") + self.pattern


class Filter:
    def __init__(self, rules, ignore_case, min_size, max_size, newer_than, older_than):
        merged = []
        for op, pat in rules:
            if op == "!":
                merged = []
            else:
                merged.append((op == "+", pat))
        self.rules = [Rule(inc, pat, ignore_case) for inc, pat in merged]
        self.has_include = any(r.include for r in self.rules)
        self.min_size, self.max_size = min_size, max_size
        self.newer_than, self.older_than = newer_than, older_than

    def check_name(self, rel):
        for r in self.rules:
            if not r.dir_only and r.re.search(rel):
                return r.include, ("命中 " + r.text())
        if self.has_include:
            return False, "没命中任何 include 规则 (有 include 时隐含 '- **')"
        return True, ""

    def dir_excluded(self, rel_dir):
        s = rel_dir.rstrip("/") + "/"
        for r in self.rules:
            if r.dir_re and r.dir_re.search(s):
                return not r.include
        return False

    def check_meta(self, st):
        if self.min_size is not None and st.st_size < self.min_size:
            return False, "小于 min-size"
        if self.max_size is not None and st.st_size > self.max_size:
            return False, "大于 max-size"
        if self.older_than is not None and st.st_mtime > self.older_than:
            return False, "不满足 min-age (太新)"
        if self.newer_than is not None and st.st_mtime < self.newer_than:
            return False, "不满足 max-age (太旧)"
        return True, ""


def read_lines(path):
    out = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith(("#", ";")):
                out.append(line)
    return out


def parse_filter_lines(lines):
    out = []
    for line in lines:
        line = line.strip()
        if line == "!":
            out.append(("!", ""))
        elif line.startswith("+ "):
            out.append(("+", line[2:].strip()))
        elif line.startswith("- "):
            out.append(("-", line[2:].strip()))
        else:
            raise ValueError("filter 规则必须以 '+ ' 或 '- ' 开头, 或者是单独的 '!': %r" % line)
    return out


class RuleAction(argparse.Action):
    """--include/--exclude/--filter 及 *-from 按命令行出现顺序追加到同一个规则列表。"""

    def __call__(self, parser, ns, values, option_string=None):
        rules = list(getattr(ns, "rules", None) or [])
        opt = (option_string or "").lstrip("-")
        try:
            if opt == "include":
                rules.append(("+", values))
            elif opt == "exclude":
                rules.append(("-", values))
            elif opt == "filter":
                rules.extend(parse_filter_lines([values]))
            elif opt == "include-from":
                rules.extend(("+", x) for x in read_lines(values))
            elif opt == "exclude-from":
                rules.extend(("-", x) for x in read_lines(values))
            elif opt == "filter-from":
                rules.extend(parse_filter_lines(read_lines(values)))
        except (OSError, ValueError) as e:
            parser.error(str(e))
        ns.rules = rules


def walk_dir(root, recursive, max_depth, marker, filt):
    def rec(d, prefix, depth):
        if marker and os.path.exists(os.path.join(d, marker)):
            return
        try:
            with os.scandir(d) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as e:
            print("读取目录失败 %s: %s" % (d, e), file=sys.stderr)
            return
        for e in entries:
            rel = prefix + e.name
            try:
                if e.is_dir(follow_symlinks=False):
                    if recursive and (not max_depth or depth < max_depth) and not filt.dir_excluded(rel):
                        yield from rec(e.path, rel + "/", depth + 1)
                elif e.is_file():
                    yield e.path, rel
            except OSError:
                continue
    yield from rec(root, "", 1)


def gather(args, filt, files_from):
    """返回 [(本地路径, 用于匹配规则的相对路径, 网盘相对路径, 是否绕过名字规则)], 被跳过的目录数。"""
    seen, cands, dirs_skipped = set(), [], 0

    def add(path, rel, remote_rel, bypass):
        ap = os.path.abspath(path)
        if ap in seen:
            return
        seen.add(ap)
        cands.append((path, rel, remote_rel, bypass))

    for pat in args.file:
        if any(c in pat for c in "*?["):
            try:
                hits = sorted(glob.glob(pat, recursive=args.recursive, include_hidden=True))
            except TypeError:  # Python < 3.11
                hits = sorted(glob.glob(pat, recursive=args.recursive))
        else:
            hits = [pat]
        if not hits:
            print("没有匹配: %s" % pat, file=sys.stderr)
            continue
        for h in hits:
            if os.path.isdir(h):
                if not args.recursive:
                    dirs_skipped += 1
                    continue
                name = os.path.basename(os.path.abspath(h))
                contents_only = h.endswith(("/", os.sep)) or not name
                for path, rel in walk_dir(h, True, args.max_depth, args.exclude_if_present, filt):
                    add(path, rel, rel if contents_only else posixpath.join(name, rel), False)
            elif os.path.isfile(h):
                b = os.path.basename(h)
                add(h, b, b, False)
            else:
                print("文件不存在: %s" % h, file=sys.stderr)
    for path in files_from:
        if os.path.isfile(path):
            b = os.path.basename(path)
            add(path, b, b, True)
        else:
            print("files-from 中的文件不存在: %s" % path, file=sys.stderr)
    return cands, dirs_skipped


def main():
    p = argparse.ArgumentParser(add_help=True, allow_abbrev=False,
                                formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog="过滤规则语法同 rclone: 第一条命中的规则生效; 有 include 规则时末尾隐含 '- **'; "
                                       "* 不跨目录, ** 跨目录, ? 单字符, [a-z] [!a-z] {a,b} {{regex}}; "
                                       "开头 / 表示锚定到根, 结尾 / 只匹配目录。")
    p.add_argument("-config", "--config", default="config.json")
    p.add_argument("-file", "--file", dest="file", nargs="+", default=[],
                   help="本地文件/通配符/目录, 可多个。" + DIR_HELP_NOTE + "; 目录以 / 结尾只传内容, 否则保留目录名")
    p.add_argument("-dest", "--dest", dest="dest", default="/", help="网盘目录, 默认 /")
    p.add_argument("-policy", "--policy", default=SIZE)
    p.add_argument("-parallel", "--parallel", type=int, default=20,
                   help="单个文件的分片并发数 (最大值), 默认 20。速度很低导致分片要传很久时会被自动强制调小, 速度恢复后加回")
    p.add_argument("-parallel-min", "--parallel-min", dest="parallel_min", type=int, default=PAR_MIN,
                   help="自动调小并发时最少保留多少个并发 (所有文件合计), 默认 %d" % PAR_MIN)
    p.add_argument("-slice-time", "--slice-time", dest="slice_time", type=float, default=PAR_SLICE_TIME,
                   help="目标: 每个分片多少秒内传完, 默认 %d。网速上限/过去 10 分钟速度中位数低到并发多了每片要传更久, 就把并发调小到刚好满足; "
                        "速度太低连最少并发也达不到时, 这个目标会自动调大 (最大 -slice-time-max)" % PAR_SLICE_TIME)
    p.add_argument("-slice-time-max", "--slice-time-max", dest="slice_time_max", type=float, default=PAR_SLICE_TIME_MAX,
                   help="速度太低时目标耗时自动调大的上限, 默认 %d 秒; 到这个上限还传不完, 并发会降到 1" % PAR_SLICE_TIME_MAX)
    p.add_argument("-parallel-window", "--parallel-window", dest="parallel_window", type=float, default=PAR_WINDOW,
                   help="自动调并发时看过去多少秒的上传速度中位数, 默认 %d (10 分钟)" % PAR_WINDOW)
    p.add_argument("-noautoparallel", "--noautoparallel", action="store_true", help="关闭速度很低时自动调小并发")
    p.add_argument("-transfers", "--transfers", type=int, default=4, help="同时上传的文件数, 默认 4 (同时分片请求数约为 transfers x parallel)")
    p.add_argument("-norapid", "--norapid", action="store_true")
    p.add_argument("-md5", "--md5", type=bool_arg, default=True)
    p.add_argument("-rotatehost", "--rotatehost", action="store_true")
    p.add_argument("-host", "--host", default="",
                   help="指定上传线路, 可多个用逗号分隔, 如 c2 / c2,c10,d 或完整域名; 只在指定的线路里择优 (一条就固定用它)。"
                        "连续 -smart-slow-secs 秒比最高网速慢 -slow-drop, 或所有分片连续重试超过 -smart-retries 次, 才扩展到全部线路并重新测试一轮")
    p.add_argument("-smart", "--smart", type=bool_arg, default=True, help="线路择优 (默认开启, -smart=false 关闭; 开了 -rotatehost 时不生效)")
    p.add_argument("-nosmart", "--nosmart", action="store_true", help="同 -smart=false")
    p.add_argument("-prefer", "--prefer", default=DEFAULT_PREFER, help="线路测试一轮时优先放进候选的线路, 逗号分隔, 默认 %s" % DEFAULT_PREFER)
    p.add_argument("-probes", "--probes", type=int, default=0,
                   help="选出优选线路后留多少个分片轮流测其他线路, 默认智能: 并发 < 8 留 1 个, 否则 2 个")
    p.add_argument("-line-round", "--line-round", dest="line_round", type=float, default=LINE_ROUND,
                   help="线路测试一轮的时间, 默认 %d 秒 (约 4 分钟); 测速线路每测满一轮才和优选线路比较" % LINE_ROUND)
    p.add_argument("-line-verify", "--line-verify", dest="line_verify", type=float, default=LINE_VERIFY,
                   help="测速线路晋升为优选线路后, 并发增多跑多久再验证, 默认 %d 秒 (3 分钟); 每个连接的速度不如另一条优选线路 (差 20 个百分点以上) 就进入冷却" % LINE_VERIFY)
    p.add_argument("-timeout", "--timeout", type=float, default=60.0,
                   help="每次分片尝试的最低时限, 默认 60 秒。到点无论快慢都中断本次尝试 (算一次 '太慢', 不冷却线路)。"
                        "速度低时会按 '分片大小 / 每片速度 x -timeout-factor + 10 秒' 自动调大, 不会被这个值卡死。0 表示关闭时限")
    p.add_argument("-ext-prob", "--ext-prob", dest="ext_prob", type=float, default=EXT_PROB,
                   help="每次分片尝试 (含每一轮重试换线路) '时限自动调大' 的概率, 默认 %g (40%%); 其余 %g 还是以前的逻辑, 到 -timeout 就换线路重试。0 = 从不调大, 1 = 总是调大" % (EXT_PROB, 1 - EXT_PROB))
    p.add_argument("-timeout-factor", "--timeout-factor", dest="timeout_factor", type=float, default=TIMEOUT_FACTOR,
                   help="自动调大时限的倍数, 默认 %g: 时限 = 分片大小 / 每片速度 x 倍数 + 10 秒" % TIMEOUT_FACTOR)
    p.add_argument("-timeout-max", "--timeout-max", dest="timeout_max", type=float, default=0,
                   help="自动调大后的时限上限 (秒), 默认 0 = 不限; 速度过低时设上限可能导致永远传不完, 不建议; 设了也不会低于 -timeout")
    p.add_argument("-norefresh", "--norefresh", action="store_true", help="只用 config 里的 access_token, 绝不刷新 (过期直接报错); 此时不要求 client_id/secret/refresh_token")
    p.add_argument("-e", "--delete", dest="delete_after", action="store_true",
                   help="上传成功 (且校验通过) 后删除本地文件; 跳过的 (网盘已有同名同大小) 和失败的不会删; -n 预览模式不会删")
    p.add_argument("-switch-conn", "--switch-conn", dest="switch_conn", type=int, default=CONN_SWITCH,
                   help="连续这么多次连不上就换线路 (c10 -> c9 -> c8 ...), 默认 %d; 对普通接口和分片都生效" % CONN_SWITCH)
    p.add_argument("-switch-slow", "--switch-slow", dest="switch_slow", type=int, default=SLOW_SWITCH,
                   help="分片连续这么多次上传太慢 (超时限没传完) 就换线路, 默认 %d" % SLOW_SWITCH)
    p.add_argument("-line-top", "--line-top", dest="line_top", type=int, default=LADDER_TOP,
                   help="换线路阶梯的起点, 默认 %d, 即 c%d -> c%d -> ... -> c2 -> c -> d (没有 c1)" % (LADDER_TOP, LADDER_TOP, LADDER_TOP - 1))
    p.add_argument("-nodata-timeout", "--nodata-timeout", dest="nodata_timeout", type=float, default=NODATA_TIMEOUT,
                   help="分片发送中连续这么多秒没有任何新数据 (含连接/握手阶段) 就立刻中断本次尝试并按 '完全连不上' 计数 (计入换线和线路冷却), 默认 %d 秒, 0 关闭" % NODATA_TIMEOUT)
    p.add_argument("-cooldown", "--cooldown", type=float, default=HOST_COOLDOWN,
                   help="线路冷却秒数: 同一条线路连续 -cool-fails 次 '完全连不上' (连接/握手失败、一个字节都没发出去、-nodata-timeout 秒无新数据) 就冷却这么久, 期间不再使用 (所有模式生效, 含智能择优/-rotatehost/-nosmart/-host)。速度低/传到一半断开/接口报错不冷却。默认 %d, 0 关闭" % HOST_COOLDOWN)
    p.add_argument("-cool-fails", "--cool-fails", dest="cool_fails", type=int, default=COOL_FAILS,
                   help="同一条线路 (所有分片合计) 连续这么多次完全连不上就进入冷却, 默认 %d" % COOL_FAILS)
    p.add_argument("-apifallback", "--apifallback", type=bool_arg, default=True,
                   help="普通接口 (列目录/precreate/create 等) 连不上时是否按 c10 -> c9 ... 换线路, 默认开启, -apifallback=false 关闭")

    g0 = p.add_argument_group("网速上限探测 / 并发重试")
    g0.add_argument("-cap-after", "--cap-after", "-cap-interval", "--cap-interval", dest="cap_after", type=float, default=CAP_AFTER,
                    help="真正上传满这么多秒 (默认 %d, 3 分钟) 时定出最高网速 (连续 -cap-window 秒速度中位数的最高值), 之后每秒继续取, 出现更高的稳定速度就刷新。"
                         "最高网速只用来: 上传剩最后几个分片时对比速度 / 速度很低时自动调小并发" % CAP_AFTER)
    g0.add_argument("-cap-window", "--cap-window", dest="cap_window", type=int, default=CAP_WINDOW,
                    help="最高网速取 '连续多少秒的速度中位数' 的最高值, 默认 %d 秒 (瞬时尖峰不算, 只认稳定后的高速度)" % CAP_WINDOW)
    g0.add_argument("-slow-drop", "--slow-drop", dest="slow_drop", type=float, default=SLOW_DROP,
                    help="指定 -host 时, 总速度比最高网速慢多少算偏低 (0~1 的小数), 默认 0.3333 即慢 1/3; 连续 -smart-slow-secs 秒偏低就扩展到全部线路")
    g0.add_argument("-race", "--race", type=int, default=RACE_WIDTH,
                    help="同一个分片最多同时走几条线路 (单个分片失败重试时 / 剩最后几个分片时加并发), 默认 %d, 1 = 关闭" % RACE_WIDTH)
    g0.add_argument("-hedge-after", "--hedge-after", dest="hedge_after", type=float, default=HEDGE_AFTER,
                    help="剩最后几个分片时, 一个分片这一轮跑了这么多秒还没传完才追加并发线路, 默认 %d 秒" % HEDGE_AFTER)
    g0.add_argument("-tail-slices", "--tail-slices", dest="tail_slices", type=int, default=TAIL_SLICES,
                    help="默认 0 = 只要还没传完的分片数少于并发上限 (空出了并发名额) 就算最后阶段; 设数字则再限制剩余不超过这个数")
    g0.add_argument("-tail-slow", "--tail-slow", dest="tail_slow", type=float, default=TAIL_SLOW,
                    help="剩最后几个分片时, 当前速度低于最高网速的这个比例才加并发 (慢很多很多), 默认 0.3333 即不到 1/3")
    g0.add_argument("-smart-slow-secs", "--smart-slow-secs", dest="smart_slow_secs", type=int, default=SMART_SLOW_SECS,
                    help="连续这么多秒总速度偏低就启用智能择优 (指定 -host 时), 默认 %d" % SMART_SLOW_SECS)
    g0.add_argument("-smart-retries", "--smart-retries", dest="smart_retries", type=int, default=SMART_RETRIES,
                    help="所有分片连续重试总数超过这个数就启用智能择优 (指定 -host 时; 期间有分片上传成功就从 0 重数), 默认 %d" % SMART_RETRIES)

    g = p.add_argument_group("文件过滤 (rclone 风格)")
    p.set_defaults(rules=[])
    g.add_argument("-include", "--include", action=RuleAction, dest="rules", metavar="PAT", help="包含 (可重复)")
    g.add_argument("-exclude", "--exclude", action=RuleAction, dest="rules", metavar="PAT", help="排除 (可重复)")
    g.add_argument("-filter", "--filter", action=RuleAction, dest="rules", metavar="RULE", help="'+ PAT' / '- PAT' / '!' (清空之前的规则)")
    g.add_argument("-include-from", "--include-from", action=RuleAction, dest="rules", metavar="FILE", help="每行一个 include 规则, # ; 开头为注释")
    g.add_argument("-exclude-from", "--exclude-from", action=RuleAction, dest="rules", metavar="FILE", help="每行一个 exclude 规则")
    g.add_argument("-filter-from", "--filter-from", action=RuleAction, dest="rules", metavar="FILE", help="每行一条 '+ PAT' / '- PAT'")
    g.add_argument("-files-from", "--files-from", dest="files_from", metavar="FILE", help="文件内每行一个本地文件路径, 绕过名字规则, 仍受大小/时间限制")
    g.add_argument("-ignore-case", "--ignore-case", action="store_true", help="规则不区分大小写")
    g.add_argument("-min-size", "--min-size", metavar="SIZE", help="最小大小, 如 100k 10M 1G, 无后缀默认 KiB, 用 b 表示字节")
    g.add_argument("-max-size", "--max-size", metavar="SIZE", help="最大大小")
    g.add_argument("-min-age", "--min-age", metavar="AGE", help="只要比这更旧的文件, 如 30m 12h 7d 2w 6M 1y 1h30m 2024-01-31")
    g.add_argument("-max-age", "--max-age", metavar="AGE", help="只要比这更新的文件")
    g.add_argument("-R", "--recursive", action="store_true", help="进入目录并递归 (默认不进入目录)")
    g.add_argument("-max-depth", "--max-depth", type=int, default=0, metavar="N", help="递归深度, 1 = 只有目录下一层文件, 0 = 不限; 大于 1 自动开启递归")
    g.add_argument("-exclude-if-present", "--exclude-if-present", metavar="NAME", help="目录里存在该文件名则整个目录跳过 (递归时有效)")
    g.add_argument("-n", "--dry-run", action="store_true", help="只列出将要上传的文件, 不连接网盘")
    g.add_argument("-v", "--verbose", action="store_true",
                   help="详细模式: 每 3 秒列出所有正在上传的分片(实时速度/重试次数/本次用时), 每 20 秒一行文件总进度, 以及各步骤详细信息")
    args = p.parse_args()

    global QUIET, VERBOSE
    VERBOSE = bool(args.verbose)

    if args.policy not in (SIZE, SKIP, OVERWRITE, RSYNC):
        print("未知重名策略 %r，可选 size | skip | overwrite | rsync" % args.policy, file=sys.stderr)
        return 2
    if (not args.file and not args.files_from) or not args.dest.startswith("/"):
        print("用法: python3 baidu-upload.py -file 本地文件或通配符 [-dest /网盘目录/] [-exclude PAT] [-include PAT] "
              "[-min-size 1M] [-R] [-n] [-v] ...  (-h 查看全部)", file=sys.stderr)
        return 2
    if args.max_depth > 1:
        args.recursive = True
    if args.transfers < 1:
        print("-transfers 必须 >= 1", file=sys.stderr)
        return 2
    if args.cool_fails < 1:
        print("-cool-fails 必须 >= 1", file=sys.stderr)
        return 2
    if args.switch_conn < 1 or args.switch_slow < 1 or args.line_top < 1:
        print("-switch-conn / -switch-slow / -line-top 必须 >= 1", file=sys.stderr)
        return 2
    if args.slice_time_max < args.slice_time:
        args.slice_time_max = args.slice_time
    if args.parallel < PAR_MIN or args.parallel_min < PAR_MIN:
        print("并发数最小是 %d, 小于 %d 不支持: -parallel 和 -parallel-min 都必须 >= %d" % (PAR_MIN, PAR_MIN, PAR_MIN), file=sys.stderr)
        return 2
    if args.slice_time <= 0 or args.parallel_window < 60:
        print("-slice-time 必须 > 0, -parallel-window 必须 >= 60", file=sys.stderr)
        return 2
    if args.line_round < 30 or args.line_verify < 10 or args.tail_slices < 0 or not (0 < args.tail_slow < 1):
        print("-line-round 必须 >= 30, -line-verify 必须 >= 10, -tail-slices 必须 >= 0, -tail-slow 必须在 0 和 1 之间", file=sys.stderr)
        return 2
    if not (0 <= args.ext_prob <= 1):
        print("-ext-prob 必须在 0 和 1 之间", file=sys.stderr)
        return 2
    if args.timeout_factor < 1 or args.timeout_max < 0:
        print("-timeout-factor 必须 >= 1, -timeout-max 必须 >= 0", file=sys.stderr)
        return 2
    if args.race < 1 or args.hedge_after <= 0:
        print("-race 必须 >= 1, -hedge-after 必须 > 0", file=sys.stderr)
        return 2
    if args.cap_after <= 0 or args.cap_window < 3:
        print("-cap-after 必须 > 0, -cap-window 必须 >= 3", file=sys.stderr)
        return 2
    if not (0 < args.slow_drop < 1):
        print("-slow-drop 必须在 0 和 1 之间 (例如 0.3333 表示慢 1/3)", file=sys.stderr)
        return 2
    if args.smart_slow_secs < 1 or args.smart_retries < 1:
        print("-smart-slow-secs / -smart-retries 必须 >= 1", file=sys.stderr)
        return 2

    now = time.time()
    try:
        min_size = parse_size(args.min_size) if args.min_size else None
        max_size = parse_size(args.max_size) if args.max_size else None
        older_than = parse_cutoff(args.min_age, now) if args.min_age else None
        newer_than = parse_cutoff(args.max_age, now) if args.max_age else None
        files_from = read_lines(args.files_from) if args.files_from else []
        filt = Filter(args.rules, args.ignore_case, min_size, max_size, newer_than, older_than)
    except (ValueError, OSError, re.error) as e:
        print("参数错误: %s" % e, file=sys.stderr)
        return 2

    if VERBOSE:
        print("[v] 详细模式已开启; 参数: parallel=%d transfers=%d policy=%s timeout=%s norapid=%s md5=%s rotatehost=%s host=%s "
              "smart=%s prefer=%s probes=%d norefresh=%s switch-conn=%d switch-slow=%d line-top=%d apifallback=%s nodata-timeout=%s "
              "race=%d hedge-after=%s cap-after=%s cap-window=%d slow-drop=%.4f smart-slow-secs=%d smart-retries=%d timeout-factor=%g timeout-max=%g ext-prob=%g" % (
                  args.parallel, args.transfers, args.policy, args.timeout, args.norapid, args.md5, args.rotatehost,
                  args.host or "-", args.smart and not args.nosmart, args.prefer or "-", args.probes, args.norefresh,
                  args.switch_conn, args.switch_slow, args.line_top, args.apifallback, args.nodata_timeout,
                  args.race, args.hedge_after, args.cap_after, args.cap_window, args.slow_drop,
                  args.smart_slow_secs, args.smart_retries, args.timeout_factor, args.timeout_max, args.ext_prob))
        if filt.rules:
            print("[v] 过滤规则 (按顺序): %s" % " | ".join(r.text() for r in filt.rules))

    cands, dirs_skipped = gather(args, filt, files_from)
    picked, excluded = [], 0
    for path, rel, remote_rel, bypass in cands:
        ok, why = True, ""
        if not bypass:
            ok, why = filt.check_name(rel)
        if ok:
            try:
                ok, why = filt.check_meta(os.stat(path))
            except OSError as e:
                ok, why = False, str(e)
        if ok:
            picked.append((path, remote_rel))
            if VERBOSE:
                print("[包含] %s%s" % (rel, "  (来自 files-from, 绕过名字规则)" if bypass else (("  (" + why + ")") if why else "")))
        else:
            excluded += 1
            if args.verbose:
                print("[排除] %s  (%s)" % (rel, why))
    if dirs_skipped:
        print("已跳过 %d 个目录 (加 -R 可进入目录)" % dirs_skipped)
    print("匹配 %d 个文件, 排除 %d 个" % (len(picked), excluded))

    base = posixpath.normpath("/" + args.dest.lstrip("/"))
    if args.dry_run:
        total = 0
        for path, remote_rel in picked:
            size = os.path.getsize(path)
            total += size
            print("[dry-run] %s -> %s (%s)" % (path, posixpath.join(base, remote_rel), convert_size(size, 2)))
        print("[dry-run] 合计 %s, 未上传" % convert_size(total, 2))
        return 0
    if not picked:
        print("未检测到上传的文件", file=sys.stderr)
        return 1

    if args.host and args.rotatehost:
        print("-host 与 -rotatehost 同时指定, 忽略 -host")
    transfers = min(args.transfers, len(picked))
    client = Client(args.config, args.parallel, args.rotatehost, args.norefresh, args.timeout,
                    args.host, args.smart and not args.nosmart, args.prefer, args.probes,
                    args.switch_conn, args.switch_slow, args.line_top, args.apifallback, args.nodata_timeout,
                    args.cooldown, args.cool_fails,
                    transfers=transfers, race_width=args.race, hedge_after=args.hedge_after,
                    smart_retries=args.smart_retries, cap_after=args.cap_after, cap_window=args.cap_window,
                    slow_drop=args.slow_drop, smart_slow_secs=args.smart_slow_secs,
                    timeout_factor=args.timeout_factor, timeout_max=args.timeout_max,
                    par_min=args.parallel_min, slice_time=args.slice_time, par_window=args.parallel_window,
                    auto_parallel=not args.noautoparallel, slice_time_max=args.slice_time_max,
                    tail_slices=args.tail_slices, tail_slow=args.tail_slow, line_round=args.line_round,
                    line_verify=args.line_verify, ext_prob=args.ext_prob)
    print("[0] 线路冷却: %s" % (
        "同一条线路连续 %d 次完全连不上 (无数据/握手失败) 冷却 %d 秒 (所有模式生效; 速度低造成的失败不冷却)" % (
            client.health.fails, int(client.health.cooldown))
        if client.health.cooldown > 0 else "关闭"))
    if client.governor.enabled:
        print("[0] 自动调并发: 开启, 最大并发 %d (-parallel x -transfers); 最高网速/过去 %d 秒上传速度中位数低到分片要传超过 %d 秒时强制调小, 最少 %d; 速度太低时目标耗时自动调大 (最大 %d 秒, 并发最少 %d, 小于 3 不支持); 速度恢复后逐步加回" % (
            client.gate.max, int(client.governor.window), int(client.governor.target), client.governor.min_limit,
            int(client.governor.target_max), client.governor.min_limit))
    else:
        print("[0] 自动调并发: 关闭 (-noautoparallel)")
    if client.slice_timeout:
        print("[0] 分片时限: -timeout %d 秒 (无数据判定 %s 秒); 每次尝试 (含每轮重试换线路) 有 %d%% 概率时限自动调大 = 分片大小 / 每片速度 x %g + %d 秒 (%s; "
              "参考总速度随机取: 最高网速的 2/3 或过去 5 分钟最高中位数), 其余 %d%% 还是以前的逻辑, 到点就换线路重试; "
              "保证至少一个分片不在调大下, 都调大了就把进度最小的立刻换线路; 调大的分片遇到更快的线路会按剩余时间决定要不要立刻换过去并调大并发上限" % (
                  int(client.slice_timeout), int(client.nodata_timeout) if client.nodata_timeout else "关闭",
                  int(round(client.ext_prob * 100)), client.timeout_factor, TIMEOUT_EXTRA,
                  "上限 %d 秒" % int(client.timeout_max) if client.timeout_max else "不设上限",
                  int(round((1 - client.ext_prob) * 100))))
    print("[0] 线路阶梯: 连续 %d 次连不上%s就换 c%d -> c%d -> ... -> c2 -> c -> d%s; 普通接口阶梯切换: %s" % (
        client.conn_switch,
        "或分片连续 %d 次太慢" % client.slow_switch if not client.rotate_host else "",
        client.ladder_top, max(1, client.ladder_top - 1),
        " (-rotatehost 时分片保持逐次轮换)" if client.rotate_host else "",
        "开启" if client.api_fallback else "关闭"))
    print("[0] 最高网速: 真正上传满 %d 秒时测出 (连续 %d 秒速度中位数的最高值, 不取瞬时尖峰), 之后一直在取, 出现更高的稳定速度就刷新; 只用来在剩最后几个分片时对比速度, 以及速度很低时自动调小并发" % (
        int(client.netmon.after), client.netmon.window))
    if client.race_width > 1:
        print("[0] 并发重试: 单个分片失败重试时, 当前线路 + c%d c%d ... 最多 %d 条线路一起传, 先传完的赢, 其余取消; "
              "还没传完的分片数%s (空出了并发名额) 且速度不到最高网速的 %d%% 时, 用空闲并发给最慢的分片追加线路 (同一分片多条线路并发)" % (
                  client.ladder_top, max(1, client.ladder_top - 1), client.race_width,
                  "不超过 %d 个且少于并发上限" % client.tail_slices if client.tail_slices else "少于并发上限",
                  int(round(client.tail_slow * 100))))
    else:
        print("[0] 并发重试: 关闭 (-race 1)")
    if client.lines is not None:
        lm_ = client.lines
        if client.user_line:
            print("[0] 线路择优: 只在指定的线路 %s 里选%s; 连续 %d 秒总速度比最高网速慢 %d%% 以上, 或所有分片连续重试超过 %d 次, 才扩展到全部线路" % (
                ",".join(short_host(h) for h in client.user_lines),
                " (只有一条, 固定使用)" if len(client.user_lines) == 1 else " (测试一轮 %d 秒, 最多优选 2 条)" % int(lm_.round_secs),
                client.netmon.slow_secs, int(round(client.netmon.drop * 100)), client.smart_retries))
        else:
            print("[0] 线路择优: 测试一轮 %d 秒 (候选 %s), 按 '平均速度 - 0.5 x 标准差' 选又快又稳的, 最多优选 2 条 (第二名差 20%% 以内才一起取); "
                  "之后优选线路并发逐渐增多, 只留 %s 个分片轮流测其他线路 (c%d -> c2 -> c -> d), 测满一轮 (%d 秒) 比优选线路好 15%% 以上才晋升, 晋升后 %d 秒验证, 不如就冷却 %d 秒" % (
                      int(lm_.round_secs), ", ".join(short_host(h) for h in lm_.cands),
                      "%d" % lm_.probes_fixed if lm_.probes_fixed else "1-2", client.ladder_top, int(lm_.round_secs),
                      int(lm_.verify_secs), int(client.health.cooldown)))
    elif args.rotatehost:
        print("[0] 线路择优: 关闭 (已启用 -rotatehost)")
    else:
        print("[0] 线路择优: 关闭%s" % (
            ", 指定线路 %s (每个分片随机选一条)" % ",".join(short_host(h) for h in client.user_lines) if client.user_line else ""))
    try:
        name, uk = client.whoami()
        print("[0] 当前账号: %s (uk=%s)%s" % (name, uk, ", -norefresh: 不会刷新 token" if args.norefresh else ""))
    except TokenExpired as e:
        print("[0] %s" % e, file=sys.stderr)
        return 1
    except Exception as e:
        print("[0] 获取当前账号信息失败: %s" % e, file=sys.stderr)
    QUIET = transfers > 1
    print()
    print("[0] 提示: 共 %d 个文件, 单个文件最大并发量为: %d, 最大同时上传文件数为: %d" % (len(picked), client.parallel, transfers))
    client.start_monitor()

    ok_ids, skip_ids, bad_ids = set(), set(), set()
    total = 0
    started = time.time()
    checks = []
    scan = args.md5 and not args.norapid

    def job(fid, path, remote_rel):
        print("[%s] 加入上传队列: %s" % (fid, path))
        try:
            for part in remote_rel.split("/"):
                if not path_legal(part):
                    raise RuntimeError("%s 路径含有非法字符" % path)
            remote = posixpath.join(base, remote_rel)
            fsize = os.path.getsize(path)  # 要在删除前取, 删了就取不到了
            n, skipped = client.upload(fid, path, remote, args.policy, scan, scan)
            if args.delete_after and not skipped:
                # client.upload() 内部已经 verify_remote 校验过网盘上的同名文件和大小, 走到这里才删
                try:
                    os.remove(path)
                    print("[%s] 已删除本地文件: %s" % (fid, path))
                except OSError as e:
                    print("[%s] 删除本地文件失败: %s: %s" % (fid, path, e), file=sys.stderr)
            return fid, "skip" if skipped else "ok", remote, fsize, n, None
        except Exception as e:
            return fid, "bad", None, 0, 0, e

    finished = [0]
    stop_progress = threading.Event()
    plan_bytes = 0
    for path, _rel in picked:
        try:
            plan_bytes += os.path.getsize(path)
        except OSError:
            pass

    def global_progress():
        # 每秒采样算实时速度; 不开 -v 时每 2 秒打印一行总进度
        tick = 0
        while not stop_progress.wait(1):
            spd = G_METER.rate()
            tick += 1
            if tick % 2:
                continue
            now = time.time()
            avg = G_DONE.get() / max(now - started, 1e-3)
            cap = client.netmon.best()
            lim = (", 并发上限 %d/%d" % (client.gate.limit, client.gate.max)) if client.gate.limit < client.gate.max else ""
            print("[进度] 已完成 %d/%d 个文件, 已上传 %s / %s, 实时 %s/s, 平均 %s/s, 用时 %s%s" % (
                finished[0], len(picked), convert_size(G_DONE.get(), 2), convert_size(plan_bytes, 2),
                convert_size(spd, 2), convert_size(avg, 2), fmt_elapsed(now - started),
                (", 最高网速 %s/s" % convert_size(cap, 2)) if cap > 0 else "") + (
                (" [%s]" % client.lines.status()) if client.lines is not None else "") + lim)

    if QUIET and not VERBOSE:
        threading.Thread(target=global_progress, daemon=True).start()
    with ThreadPoolExecutor(max_workers=transfers) as pool:
        futs = [pool.submit(job, str(i), path, rel) for i, (path, rel) in enumerate(picked, 1)]
        for fut in as_completed(futs):
            fid, status, remote, size, n, err = fut.result()
            finished[0] += 1
            if status == "bad":
                print("[%s] 上传文件失败, %s" % (fid, err), file=sys.stderr)
                bad_ids.add(fid)
                continue
            total += n
            checks.append((fid, remote, size))
            (skip_ids if status == "skip" else ok_ids).add(fid)
    stop_progress.set()
    client.stop_monitor()
    checks.sort(key=lambda x: int(x[0]))

    if client.lines is not None:
        for line in client.lines.summary():
            print("[line] " + line)
    print("[cap] " + client.netmon.summary())
    elapsed = time.time() - started
    print("\n上传结束, 时间: %s, 总大小: %s, 平均速度: %s/s" % (
        fmt_elapsed(elapsed), convert_size(total), convert_size(total / max(elapsed, 1e-3), 2)))
    if checks:
        print("开始核对目标目录同名文件及大小...")
        for fid, remote, size in checks:
            try:
                client.verify_remote(fid, remote, size)
            except Exception as e:
                print("[%s] %s" % (fid, e), file=sys.stderr)
                ok_ids.discard(fid)
                skip_ids.discard(fid)
                bad_ids.add(fid)
    sys.stderr.flush()
    print("%d个文件上传成功  %d个跳过  %d个失败" % (len(ok_ids), len(skip_ids), len(bad_ids)))
    return 1 if bad_ids else 0


if __name__ == "__main__":
    sys.exit(main())
