# -*- coding: utf-8 -*-
"""
無人機足球 區網連線對戰伺服器（中繼）
================================================
· 只用 Python 標準函式庫，不需要 pip 安裝任何套件，沒有網際網路也能用。
· 執行在「主機」電腦（第 4 台，觀戰兼跑比賽）上；主機與 3 位玩家的網頁都連到這裡。
· 伺服器本身不跑遊戲，只負責轉送訊息：
    玩家 → 伺服器 → 主機：按鍵與指令（起飛／降落）
    主機 → 伺服器 → 玩家：比賽狀態（每秒約 30 次）、通知、特效事件
· 預設埠號 8790（避開手把橋接程式使用的 8765）。用法：python lan_server.py [埠號]
"""
import asyncio
import base64
import hashlib
import json
import socket
import struct
import sys
import time

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8790
GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
ROLES = ['host', 'b-atk', 'b-def1', 'b-def2']
ROLE_NAMES = {'host': '主機（觀戰）', 'b-atk': '藍隊前鋒機', 'b-def1': '藍隊防守機1', 'b-def2': '藍隊防守機2'}
MAX_BUFFER = 512 * 1024   # 某台電腦網路卡住時，暫存超過這個量就先丟掉該台的比賽狀態，避免拖慢其他人

clients = {}   # role -> Conn


def log(msg):
    print(time.strftime('%H:%M:%S'), msg, flush=True)


class Conn:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.role = None
        self.addr = writer.get_extra_info('peername')
        self.closed = False

    # ---------- WebSocket 傳送（伺服器端不加遮罩）----------
    def send_frame(self, opcode, payload: bytes):
        if self.closed:
            return
        n = len(payload)
        if n < 126:
            header = struct.pack('!BB', 0x80 | opcode, n)
        elif n < 65536:
            header = struct.pack('!BBH', 0x80 | opcode, 126, n)
        else:
            header = struct.pack('!BBQ', 0x80 | opcode, 127, n)
        try:
            self.writer.write(header + payload)   # 一次寫入整個訊框，不會和其他訊息交錯
        except Exception:
            self.closed = True

    def send_json(self, obj, droppable=False):
        if droppable and self.writer.transport.get_write_buffer_size() > MAX_BUFFER:
            return
        self.send_frame(0x1, json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))

    # ---------- WebSocket 接收 ----------
    async def recv_message(self):
        """回傳一則完整的文字訊息（str）；連線關閉時回傳 None。"""
        chunks, msg_opcode = [], None
        while True:
            head = await self.reader.readexactly(2)
            fin, opcode = head[0] & 0x80, head[0] & 0x0F
            masked, n = head[1] & 0x80, head[1] & 0x7F
            if n == 126:
                n = struct.unpack('!H', await self.reader.readexactly(2))[0]
            elif n == 127:
                n = struct.unpack('!Q', await self.reader.readexactly(8))[0]
            if n > 4 * 1024 * 1024:
                return None
            mask = await self.reader.readexactly(4) if masked else b'\x00\x00\x00\x00'
            data = bytearray(await self.reader.readexactly(n))
            for i in range(n):
                data[i] ^= mask[i & 3]
            if opcode == 0x8:          # 關閉
                self.send_frame(0x8, b'')
                return None
            if opcode == 0x9:          # ping → pong
                self.send_frame(0xA, bytes(data))
                continue
            if opcode == 0xA:          # pong
                continue
            if opcode in (0x1, 0x2):
                msg_opcode = opcode
                chunks = [bytes(data)]
            elif opcode == 0x0:        # 分段訊息的後續段
                chunks.append(bytes(data))
            if fin and msg_opcode is not None:
                return b''.join(chunks).decode('utf-8', 'replace')


def roster():
    return {'t': 'roster', 'host': 'host' in clients, 'players': {r: (r in clients) for r in ROLES if r != 'host'}}


def broadcast(obj, exclude=None, droppable=False):
    for c in list(clients.values()):
        if c is not exclude:
            c.send_json(obj, droppable)


async def handshake(conn):
    """處理 HTTP 升級請求；一般瀏覽器開啟網址時回傳狀態頁（方便確認連得到）。"""
    raw = await conn.reader.readuntil(b'\r\n\r\n')
    lines = raw.decode('latin-1').split('\r\n')
    headers = {}
    for line in lines[1:]:
        if ':' in line:
            k, v = line.split(':', 1)
            headers[k.strip().lower()] = v.strip()
    key = headers.get('sec-websocket-key')
    if headers.get('upgrade', '').lower() != 'websocket' or not key:
        online = '、'.join(ROLE_NAMES[r] for r in ROLES if r in clients) or '（尚無）'
        body = f'<meta charset="utf-8"><h3>無人機足球區網伺服器運作中</h3><p>目前連線：{online}</p>'.encode('utf-8')
        conn.writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: '
                          + str(len(body)).encode() + b'\r\nConnection: close\r\n\r\n' + body)
        await conn.writer.drain()
        return False
    accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    conn.writer.write(('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                       f'Sec-WebSocket-Accept: {accept}\r\n\r\n').encode())
    await conn.writer.drain()
    return True


async def handle(reader, writer):
    conn = Conn(reader, writer)
    try:
        if not await handshake(conn):
            writer.close()
            return
        while True:
            text = await conn.recv_message()
            if text is None:
                break
            try:
                msg = json.loads(text)
            except ValueError:
                continue
            t = msg.get('t')

            if t == 'hello':
                role = msg.get('role')
                if role not in ROLES:
                    conn.send_json({'t': 'error', 'msg': '未知的角色'})
                    continue
                old = clients.get(role)
                if old is not None and old is not conn:
                    # 同一角色重新連線（例如重新整理網頁）：讓新的連線接手，舊的關掉
                    old.send_json({'t': 'error', 'msg': '此角色已在另一個視窗登入，這個視窗已被取代'})
                    old.closed = True
                    try:
                        old.writer.close()
                    except Exception:
                        pass
                if conn.role and clients.get(conn.role) is conn:
                    del clients[conn.role]
                conn.role = role
                clients[role] = conn
                conn.send_json({'t': 'welcome', 'role': role})
                log(f'加入：{ROLE_NAMES[role]}  {conn.addr[0] if conn.addr else ""}')
                broadcast(roster())
                if role != 'host' and 'host' in clients:
                    clients['host'].send_json({'t': 'join', 'from': role})
                continue

            if conn.role is None:
                continue

            if conn.role == 'host':
                # 主機送出的訊息：有指定 to 就只送給那位玩家，否則送給所有玩家
                to = msg.pop('to', None)
                droppable = (t == 's')   # 比賽狀態每秒很多次，網路塞住時可以丟；通知與事件不丟
                if to:
                    c = clients.get(to)
                    if c:
                        c.send_json(msg, droppable)
                else:
                    broadcast(msg, exclude=conn, droppable=droppable)
            else:
                # 玩家送出的訊息（按鍵、起飛／降落指令、ping）一律轉給主機，並標上是誰送的
                if t == 'ping':
                    conn.send_json({'t': 'pong', 'c': msg.get('c')})
                    continue
                host = clients.get('host')
                if host:
                    msg['from'] = conn.role
                    host.send_json(msg)
            if writer.transport.get_write_buffer_size() > 0:
                await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError, asyncio.LimitOverrunError, OSError):
        pass
    finally:
        conn.closed = True
        if conn.role and clients.get(conn.role) is conn:
            del clients[conn.role]
            log(f'離開：{ROLE_NAMES[conn.role]}')
            broadcast(roster())
            if conn.role != 'host' and 'host' in clients:
                clients['host'].send_json({'t': 'leave', 'from': conn.role})
        try:
            writer.close()
        except Exception:
            pass


def lan_addresses():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:   # 不會真的送出封包，只是讓系統選出對外的網卡位址
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('192.168.0.1', 9))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith('127.'))


async def main():
    server = await asyncio.start_server(handle, '0.0.0.0', PORT)
    print('=' * 60)
    print(' 無人機足球 區網連線對戰伺服器')
    print('=' * 60)
    ips = lan_addresses()
    if ips:
        print(' 請在玩家電腦的連線畫面輸入以下其中一個伺服器位址：')
        for ip in ips:
            print(f'     ws://{ip}:{PORT}')
    else:
        print(f' 找不到區網位址，請用 ipconfig 查詢本機 IPv4 位址，格式為 ws://<IP>:{PORT}')
    print(f' 主機（本機）可直接使用：ws://127.0.0.1:{PORT}')
    print(' 第一次執行時若跳出 Windows 防火牆視窗，請勾選「私人網路」並允許存取。')
    print(' 關閉這個視窗即停止伺服器。')
    print('-' * 60, flush=True)
    async with server:
        await server.serve_forever()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
