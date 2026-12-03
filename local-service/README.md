# VieNeu-TTS local service

Dịch vụ chuyển văn bản thành giọng nói chạy cục bộ trên GPU, dùng chung cho mọi
dự án trên máy. Mã nằm hoàn toàn trong thư mục này; không sửa file nào khác của dự án.

- `server.py` bọc FastAPI `app` của `apps/openai_speech.py`, chỉ nghe ở
  `127.0.0.1:8765` và **tự thoát khi rảnh** (mặc định 60 phút không có
  `POST /v1/audio/speech`), nhờ đó VRAM được trả lại.
- `tts.py` là client (chỉ dùng thư viện chuẩn): bật server khi cần, gọi API,
  ghi file WAV, in đường dẫn tuyệt đối.
- `install.ps1` cài đặt/sửa chữa, chạy lại nhiều lần vẫn an toàn.
- `SKILL.md` là skill cho Claude Code.

## Bố trí thư mục

```
ROOT\              (mặc định D:\Tools\vieneu-tts)
  repo\            checkout này (repo\local-service\ là mã ở đây)
  uv\              uv, cache của uv, Python do uv quản lý
  hf\              cache Hugging Face (model ~ vài GB)
  tmp\             TEMP/TMP của các process dịch vụ, file pid và file khóa
  output\          nơi lưu WAV khi không truyền --out
  logs\            server.log (xoay vòng 5 MB x 3), server.stdout.log
```

`ROOT` được suy ra từ vị trí mã (thư mục cha của `repo`), có thể ghi đè bằng
biến `VIENEU_ROOT`. Các biến `UV_*`, `HF_HOME`, `TEMP`, `TMP` chỉ được đặt bên
trong process của `install.ps1`, `tts.py` và `server.py`; biến môi trường của
user/hệ thống không bị đụng tới.

## Cài đặt

```powershell
powershell -ExecutionPolicy Bypass -File D:\Tools\vieneu-tts\repo\local-service\install.ps1 -Root D:\Tools\vieneu-tts
```

Trên máy mới chưa có checkout, thêm `-RepoUrl https://github.com/<tài-khoản>/VieNeu-TTS.git`.
`-ForceSkill` ghi đè skill đã có; `-SkipSkill` bỏ qua bước cài skill.

## Cách dùng

```powershell
$py  = "D:\Tools\vieneu-tts\repo\.venv\Scripts\python.exe"
$tts = "D:\Tools\vieneu-tts\repo\local-service\tts.py"

& $py $tts --text "Xin chào, đây là bài kiểm tra." --out hello.wav
& $py $tts --text-file kich-ban.txt --out kich-ban.wav --voice "Mai Anh"
& $py $tts --list-voices
& $py $tts --status
```

- stdout chỉ có đường dẫn tuyệt đối của file WAV (48 kHz, mono, 16-bit);
  tiến trình và thời gian ở stderr.
- Mã thoát: 0 thành công, 2 đầu vào sai (text rỗng, quá 20.000 ký tự, giọng không
  tồn tại, `--out` không phải `.wav`), 1 lỗi khác.
- Lần gọi đầu sau khi server tắt mất khoảng 20–40 giây để nạp model (lần đầu tiên
  còn phải tải model). Khi server đang chạy, một câu ngắn mất khoảng 1–2 giây.
- Nhiều dự án gọi cùng lúc: một file khóa (`tmp\server-start.lock`) bảo đảm chỉ
  một server được bật; các request dùng chung server (GPU phục vụ tối đa 16 stream).
  Khi server trả 429, `tts.py` chờ theo `Retry-After` rồi thử lại.
- Nếu stream bị đứt giữa chừng, file tạm `*.wav.part` bị xóa và lệnh trả mã 1;
  không có file WAV hỏng nào được để lại.

## Giọng riêng (clone giọng)

Clone giọng của bạn từ một clip **3–8 giây** (wav, m4a, mp3, flac, ogg...; m4a/mp3
cần `ffmpeg` trong PATH). Clip được chuyển sang WAV, cắt khoảng lặng, khử nhiễu,
và chỉ khoảng 8 giây đầu được dùng.

```powershell
& $py $tts --add-voice "Giọng của tôi" --clip C:\duong\dan\giong-toi.m4a --description "Giọng tự thu"
& $py $tts --text "Xin chào." --voice "Giọng của tôi" --out chao.wav
& $py $tts --remove-voice "Giọng của tôi"
```

- Giọng được lưu ở `ROOT\voices\` (clip WAV + `voices.json`), **ngoài repo** nên
  không bao giờ bị commit. Mỗi lần server khởi động, các giọng này được đăng ký
  lại (mất thêm vài giây).
- Thêm lại cùng tên sẽ thay giọng cũ. Không được trùng tên giọng có sẵn.
- `--no-denoise` nếu clip đã sạch.
- Mẹo thu: phòng yên tĩnh, bắt đầu nói ngay, đọc liền 1–2 câu tiếng Việt với đúng
  phong cách bạn muốn (model bắt chước cả cách đọc của clip). Không cần số hay
  tiếng Anh trong clip.
- Khi đăng ký, thư viện ghi file tạm ngắn hạn vào `%USERPROFILE%\.cache\vieneu\tmp`
  (bị xóa ngay sau đó).

## Tắt server thủ công

```powershell
& $py $tts --stop
```

Lệnh gửi `POST /local/shutdown` (header `X-VieNeu-Local: 1`); server thoát êm
ngay khi không còn request nào đang chạy. Nếu server bị treo:

```powershell
Stop-Process -Id (Get-Content D:\Tools\vieneu-tts\tmp\server.pid)
```

## Đổi thời gian chờ

Server đọc `VIENEU_IDLE_MINUTES` (số phút, cho phép số thập phân, mặc định 60)
**lúc khởi động**. Server được bật bởi `tts.py` thừa hưởng môi trường của lệnh
gọi, vì vậy:

```powershell
& $py $tts --stop
$env:VIENEU_IDLE_MINUTES = "15"     # chỉ trong cửa sổ PowerShell này
& $py $tts --text "Thử." --out thu.wav
```

Server chỉ tắt khi đồng thời: không có request `POST /v1/audio/speech` nào đang
chạy (đếm tới khi stream kết thúc, kể cả lỗi hoặc client ngắt) và đã qua đủ thời
gian chờ kể từ lúc server sẵn sàng hoặc request cuối cùng kết thúc. `/health`
không làm reset đồng hồ.

Các biến khác của `apps/openai_speech.py` (`VIENEU_BACKEND`, `VIENEU_MAX_STREAMS`,
`VIENEU_QUEUE_TIMEOUT`, ...) cũng được truyền qua theo cách tương tự.

## Gỡ cài đặt

```powershell
& $py $tts --stop
Remove-Item -Recurse -Force "$env:USERPROFILE\.claude\skills\vieneu-tts"
Remove-Item -Recurse -Force D:\Tools\vieneu-tts
Remove-Item -Recurse -Force "$env:USERPROFILE\.cache\vieneu" -ErrorAction SilentlyContinue
```

Lưu ý: lệnh thứ ba xóa cả các giọng riêng trong `D:\Tools\vieneu-tts\voices\`.
Muốn giữ chúng thì chép thư mục đó ra trước.

Không có biến môi trường, dịch vụ Windows hay tác vụ hẹn giờ nào cần dọn thêm.
Nếu venv được tạo từ một Python có sẵn trên máy (xem `home` trong
`repo\.venv\pyvenv.cfg`), Python đó không bị ảnh hưởng.
