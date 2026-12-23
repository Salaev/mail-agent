// Деплой почтового агента на Raspberry Pi по SSH (пароль из env PI_PASS).
// Требует пакет ssh2 (ставится в ~/.sshpi: npm i ssh2).
//
//   PI_HOST=<ip> PI_PASS=... node deploy_pi.js check
//   PI_HOST=<ip> PI_PASS=... node deploy_pi.js run "<shell-команда>"
//   PI_HOST=<ip> PI_PASS=... node deploy_pi.js put <localFile> <remotePath> [modeOctal]
//
// Переменные окружения: PI_HOST (IP/хост Pi, обязательно), PI_USER (root), PI_PORT (22), PI_PASS (обязательно).
const path = require('path');
const os = require('os');
let ssh2;
try { ssh2 = require('ssh2'); } catch (e) { ssh2 = require(path.join(os.homedir(), '.sshpi', 'node_modules', 'ssh2')); }
const { Client } = ssh2;

const HOST = process.env.PI_HOST;
const USER = process.env.PI_USER || 'root';
const PORT = parseInt(process.env.PI_PORT || '22', 10);
const PASS = process.env.PI_PASS;
if (!PASS) { console.error('PI_PASS не задан'); process.exit(1); }
if (!HOST) { console.error('PI_HOST не задан'); process.exit(1); }

function conn() {
  return new Promise((resolve, reject) => {
    const c = new Client();
    c.on('ready', () => resolve(c)).on('error', reject)
      .connect({ host: HOST, port: PORT, username: USER, password: PASS, readyTimeout: 20000 });
  });
}
function exec(c, cmd) {
  return new Promise((resolve, reject) => {
    c.exec(cmd, (err, stream) => {
      if (err) return reject(err);
      let out = '';
      stream.on('data', d => { out += d; process.stdout.write(d); });
      stream.stderr.on('data', d => { out += d; process.stderr.write(d); });
      stream.on('close', code => resolve({ code, out }));
    });
  });
}
function put(c, local, remote, mode) {
  return new Promise((resolve, reject) => {
    if (process.env.PI_DEBUG) console.error('[put] local=%j remote=%j mode=%j', local, remote, mode);
    c.sftp((err, sftp) => {
      if (err) return reject(err);
      sftp.fastPut(local, remote, err => {
        if (err) { if (process.env.PI_DEBUG) console.error('[fastPut error]', err.code, err.message); sftp.end(); return reject(err); }
        if (mode) sftp.chmod(remote, mode, () => { sftp.end(); resolve(); });
        else { sftp.end(); resolve(); }
      });
    });
  });
}
const CHECK = `cat /etc/os-release | head -2; python3 --version; systemctl --version | head -1; timedatectl | grep -i "Time zone"; df -h / | tail -1; free -m | head -2; hostname; uptime | head -1; timeout 8 bash -c '</dev/tcp/imap.mail.ru/993' && echo imap-OK || echo imap-FAIL; timeout 8 bash -c '</dev/tcp/api.telegram.org/443' && echo telegram-OK || echo telegram-FAIL; timeout 8 bash -c '</dev/tcp/api.deepseek.com/443' && echo deepseek-OK || echo deepseek-FAIL`;

(async () => {
  const [cmd, ...rest] = process.argv.slice(2);
  if (!cmd || !['check', 'run', 'put'].includes(cmd)) {
    console.error('usage: deploy_pi.js check | run "<cmd>" | put <local> <remote> [mode]');
    process.exit(2);
  }
  const c = await conn();
  try {
    if (cmd === 'check') {
      const { code } = await exec(c, CHECK);
      process.exitCode = code || 0;
    } else if (cmd === 'run') {
      const { code } = await exec(c, rest.join(' '));
      process.exitCode = code || 0;
    } else if (cmd === 'put') {
      const [local, remote, mode] = rest;
      if (!local || !remote) { console.error('usage: deploy_pi.js put <local> <remote> [modeOctal]'); process.exitCode = 2; return; }
      await put(c, path.resolve(local).replace(/\\/g, '/'), remote, mode ? parseInt(mode, 8) : null);
      console.log('uploaded:', remote);
    }
  } finally { c.end(); }
})().catch(e => { console.error('SSH ERROR:', e && e.stack ? e.stack : (e && e.message ? e.message : e)); process.exit(1); });
