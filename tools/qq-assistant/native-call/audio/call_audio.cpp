#define NOMINMAX
#include <windows.h>
#include <audioclient.h>
#include <audiopolicy.h>
#include <tlhelp32.h>
#include <audioclientactivationparams.h>
#include <propsys.h>
#include <propkeydef.h>
#include <initguid.h>
#include <functiondiscoverykeys_devpkey.h>
#include <mmdeviceapi.h>
#include <wrl.h>
#include <algorithm>
#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cwctype>
#include <memory>
#include <stdexcept>
#include <string>
#include <thread>
#include <unordered_map>
#include <vector>

using Microsoft::WRL::ComPtr;
using Microsoft::WRL::Make;
using Microsoft::WRL::RuntimeClass;
using Microsoft::WRL::RuntimeClassFlags;
using Microsoft::WRL::ClassicCom;
using Microsoft::WRL::FtmBase;

namespace {
constexpr DWORD sampleRate = 16000;
constexpr DWORD maxPlayBytes = sampleRate * 2 * 300;
struct Failure { const char* stage; HRESULT result; };
void check(HRESULT hr, const char* stage) {
    if (FAILED(hr)) throw Failure{stage, hr};
}
struct Handle {
    HANDLE value;
    explicit Handle(HANDLE h) : value(h) {
        if (!h || h == INVALID_HANDLE_VALUE) throw Failure{"handle", HRESULT_FROM_WIN32(GetLastError())};
    }
    Handle(const Handle&) = delete;
    ~Handle() { CloseHandle(value); }
};
WAVEFORMATEX format() {
    WAVEFORMATEX f = {};
    f.wFormatTag = WAVE_FORMAT_PCM;
    f.nChannels = 1;
    f.nSamplesPerSec = sampleRate;
    f.wBitsPerSample = 16;
    f.nBlockAlign = 2;
    f.nAvgBytesPerSec = sampleRate * f.nBlockAlign;
    return f;
}
DWORD number(const wchar_t* s, DWORD max) {
    if (!*s || wcsspn(s, L"0123456789") != wcslen(s)) throw std::runtime_error("invalid positive integer");
    errno = 0;
    unsigned long n = wcstoul(s, nullptr, 10);
    if (!n || n > max || errno) throw std::runtime_error("integer outside supported range");
    return n;
}
std::wstring lower(std::wstring s) {
    std::transform(s.begin(), s.end(), s.begin(), [](wchar_t c) { return (wchar_t)towlower(c); });
    return s;
}
std::string jsonString(const std::wstring& wide) {
    const int size = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, wide.c_str(), -1, nullptr, 0, nullptr, nullptr);
    if (!size) throw std::runtime_error("invalid endpoint name");
    std::string utf8(size, '\0');
    if (!WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, wide.c_str(), -1, utf8.data(), size, nullptr, nullptr))
        throw std::runtime_error("invalid endpoint name");
    utf8.pop_back();
    std::string out = "\"";
    for (unsigned char c : utf8) {
        if (c == '"' || c == '\\') out += '\\';
        if (c < 32) {
            char escaped[8];
            sprintf_s(escaped, "\\u%04x", static_cast<unsigned>(c));
            out += escaped;
        } else out += static_cast<char>(c);
    }
    return out + '"';
}

struct Endpoint { std::wstring id, name, hardware; ComPtr<IMMDevice> device; };
std::wstring property(IPropertyStore* store, REFPROPERTYKEY key) {
    PROPVARIANT v{};
    const HRESULT hr = store->GetValue(key, &v);
    std::wstring result;
    if (SUCCEEDED(hr) && v.vt == VT_LPWSTR && v.pwszVal) result = v.pwszVal;
    PropVariantClear(&v);
    return result;
}
std::vector<Endpoint> cables(EDataFlow flow = eRender) {
    ComPtr<IMMDeviceEnumerator> mm;
    check(CoCreateInstance(__uuidof(MMDeviceEnumerator), nullptr, CLSCTX_ALL, IID_PPV_ARGS(&mm)), "devices");
    ComPtr<IMMDeviceCollection> list;
    check(mm->EnumAudioEndpoints(flow, DEVICE_STATE_ACTIVE, &list), "endpoints");
    UINT count = 0; check(list->GetCount(&count), "endpoint count");
    std::vector<Endpoint> matches;
    for (UINT i = 0; i < count; ++i) {
        ComPtr<IMMDevice> device;
        ComPtr<IPropertyStore> props;
        if (FAILED(list->Item(i, &device)) || FAILED(device->OpenPropertyStore(STGM_READ, &props))) continue;
        const auto name = property(props.Get(), PKEY_Device_FriendlyName);
        const auto hardware = lower(property(props.Get(), PKEY_DeviceInterface_FriendlyName));
        // The controller/interface name comes from the driver. A renamed physical
        // speaker with a plausible endpoint label must never pass this check.
        if (hardware.find(L"vb-audio") == std::wstring::npos || hardware.find(L"cable") == std::wstring::npos) continue;
        LPWSTR raw = nullptr;
        check(device->GetId(&raw), "endpoint id");
        std::unique_ptr<wchar_t, decltype(&CoTaskMemFree)> id(raw, CoTaskMemFree);
        matches.push_back({id.get(), name, hardware, device});
    }
    return matches;
}

Endpoint activeCable(const std::wstring& id) {
    const auto endpoints = cables();
    const auto selected = std::find_if(endpoints.begin(), endpoints.end(),
        [&](const Endpoint& ep) { return ep.id == id; });
    if (selected == endpoints.end()) throw std::runtime_error("selected active VB-CABLE render endpoint not found");
    return *selected;
}
void requireSeparateOutput(const Endpoint& selected, IMMDevice* output) {
    ComPtr<IPropertyStore> props;
    check(output->OpenPropertyStore(STGM_READ, &props), "default output properties");
    const auto hardware = lower(property(props.Get(), PKEY_DeviceInterface_FriendlyName));
    if (hardware.empty()) throw std::runtime_error("could not identify Windows default output driver");
    // Standard and 16-channel render endpoints feed the same virtual microphone.
    // Compare their driver interface, which is independent of the user-editable label.
    if (hardware == selected.hardware) throw std::runtime_error("call cable is a Windows default output");
}
ComPtr<IMMDevice> checkRoute(const std::wstring& id) {
    const auto selected = activeCable(id);
    ComPtr<IMMDeviceEnumerator> mm;
    check(CoCreateInstance(__uuidof(MMDeviceEnumerator), nullptr, CLSCTX_ALL, IID_PPV_ARGS(&mm)), "route devices");
    for (const auto role : {eConsole, eMultimedia, eCommunications}) {
        ComPtr<IMMDevice> system;
        check(mm->GetDefaultAudioEndpoint(eRender, role, &system), "Windows default output");
        requireSeparateOutput(selected, system.Get());
    }
    return selected.device;
}

// The output pipe can block if the parent stops consuming PCM. Check the route
// on its own COM thread so even a stalled write cannot keep this helper alive.
class RouteWatch {
    Handle stop{CreateEventW(nullptr, TRUE, FALSE, nullptr)};
    std::thread worker;
public:
    explicit RouteWatch(const std::wstring& id) : worker([this, id]() {
        try {
            check(CoInitializeEx(nullptr, COINIT_MULTITHREADED), "route COM initialization");
            for (;;) {
                const DWORD status = WaitForSingleObject(stop.value, 500);
                if (status == WAIT_OBJECT_0) break;
                if (status != WAIT_TIMEOUT) throw std::runtime_error("could not monitor audio route");
                checkRoute(id);
            }
            CoUninitialize();
        } catch (...) {
            // Only this single-purpose PCM child exits. In particular, do not
            // wait for the PCM writer or alter Windows devices during shutdown.
            std::_Exit(2);
        }
    }) {}
    ~RouteWatch() { SetEvent(stop.value); worker.join(); }
};

class Activated final : public RuntimeClass<RuntimeClassFlags<ClassicCom>, FtmBase, IActivateAudioInterfaceCompletionHandler> {
public:
    Handle done{CreateEventW(nullptr, TRUE, FALSE, nullptr)};
    HRESULT result = E_PENDING;
    ComPtr<IAudioClient> audio;
    STDMETHOD(ActivateCompleted)(IActivateAudioInterfaceAsyncOperation* operation) noexcept override {
        ComPtr<IUnknown> unknown;
        HRESULT activation = E_FAIL;
        result = operation->GetActivateResult(&activation, &unknown);
        if (SUCCEEDED(result)) result = activation;
        if (SUCCEEDED(result)) result = unknown.As(&audio);
        SetEvent(done.value);
        return S_OK;
    }
};
void validateTarget(HANDLE process) {
    wchar_t path[32768]; DWORD n = _countof(path);
    if (!QueryFullProcessImageNameW(process, 0, path, &n)) throw std::runtime_error("could not identify target");
    const std::wstring full(path, n);
    if (lower(full.substr(full.find_last_of(L"\\/") + 1)) == L"qq.exe") return;
    // Allows silent regression checks without opening QQ or the microphone.
    wchar_t own[32768];
    DWORD length = GetModuleFileNameW(nullptr, own, _countof(own));
    if (length && length < _countof(own) && lower(full) == lower(std::wstring(own, length))) return;
    throw std::runtime_error("target must be the verified QQ process or this tool's test fixture");
}

bool familyOnMicrophone(IAudioSessionManager2* manager, DWORD root) {
    ComPtr<IAudioSessionEnumerator> sessions;
    check(manager->GetSessionEnumerator(&sessions), "microphone sessions");
    int count = 0;
    check(sessions->GetCount(&count), "microphone session count");
    std::vector<DWORD> clients;
    for (int i = 0; i < count; ++i) {
        ComPtr<IAudioSessionControl> session;
        ComPtr<IAudioSessionControl2> details;
        AudioSessionState state{};
        DWORD pid = 0;
        if (SUCCEEDED(sessions->GetSession(i, &session)) && SUCCEEDED(session->GetState(&state))
                && state == AudioSessionStateActive && SUCCEEDED(session.As(&details))
                && details->GetProcessId(&pid) == S_OK && pid != 0) {
            if (pid == root) return true;
            clients.push_back(pid);
        }
    }
    if (clients.empty()) return false;
    Handle snapshot(CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0));
    PROCESSENTRY32W entry{};
    entry.dwSize = sizeof(entry);
    std::unordered_map<DWORD, DWORD> parents;
    if (Process32FirstW(snapshot.value, &entry)) {
        do { parents.emplace(entry.th32ProcessID, entry.th32ParentProcessID); }
        while (Process32NextW(snapshot.value, &entry));
    }
    for (DWORD pid : clients) {
        for (int depth = 0; pid && depth < 32; ++depth) {
            if (pid == root) return true;
            auto parent = parents.find(pid);
            if (parent == parents.end() || parent->second == pid) break;
            pid = parent->second;
        }
    }
    return false;
}

ComPtr<IMMDevice> cableMicrophone(const std::wstring& id) {
    const auto render = activeCable(id);
    checkRoute(id);
    ComPtr<IMMDevice> mic;
    for (auto& endpoint : cables(eCapture)) {
        if (endpoint.hardware != render.hardware ||
                lower(endpoint.name) != L"cable output (vb-audio virtual cable)") continue;
        if (mic) throw std::runtime_error("ambiguous call microphone");
        mic = endpoint.device;
    }
    return mic;
}

bool waitCallMic(const std::wstring& id, DWORD pid, DWORD duration, DWORD stable = 0) {
    auto mic = cableMicrophone(id);
    if (!mic) return false;
    Handle target(OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, FALSE, pid));
    validateTarget(target.value);
    ComPtr<IAudioSessionManager2> manager;
    check(mic->Activate(__uuidof(IAudioSessionManager2), CLSCTX_ALL, nullptr,
          reinterpret_cast<void**>(manager.GetAddressOf())), "call microphone sessions");
    const ULONGLONG deadline = GetTickCount64() + duration;
    ULONGLONG activeSince = 0;
    while (WaitForSingleObject(target.value, 0) == WAIT_TIMEOUT) {
        const ULONGLONG now = GetTickCount64();
        if (familyOnMicrophone(manager.Get(), pid)) {
            if (!activeSince) activeSince = now;
            if (now - activeSince >= stable) return true;
        } else activeSince = 0;
        if (now >= deadline) break;
        Sleep(static_cast<DWORD>(std::min<ULONGLONG>(100, deadline - now)));
    }
    return false;
}

void fixtureOpenMic(const std::wstring& id, DWORD duration) {
    // Exercise real Windows microphone session ownership. Do not read or copy samples.
    auto mic = cableMicrophone(id);
    if (!mic) throw std::runtime_error("missing test cable");
    ComPtr<IAudioClient> audio;
    check(mic->Activate(__uuidof(IAudioClient), CLSCTX_ALL, nullptr,
          reinterpret_cast<void**>(audio.GetAddressOf())), "open test microphone");
    WAVEFORMATEX* raw = nullptr;
    check(audio->GetMixFormat(&raw), "test microphone format");
    std::unique_ptr<WAVEFORMATEX, decltype(&CoTaskMemFree)> mix(raw, CoTaskMemFree);
    check(audio->Initialize(AUDCLNT_SHAREMODE_SHARED, 0, 0, 0, mix.get(), nullptr), "test microphone init");
    check(audio->Start(), "start test microphone");
    std::fputs("READY\n", stderr); fflush(stderr);
    Sleep(duration);
    check(audio->Stop(), "stop test microphone");
}

void writePcm(HANDLE output, const BYTE* data, DWORD length) {
    while (length) {
        DWORD written = 0;
        if (!WriteFile(output, data, length, &written, nullptr) || !written)
            throw Failure{"PCM output", HRESULT_FROM_WIN32(GetLastError() ? GetLastError() : ERROR_WRITE_FAULT)};
        data += written;
        length -= written;
    }
}
void capture(DWORD pid, DWORD duration, const wchar_t* cable = nullptr) {
    Handle process(OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, FALSE, pid));
    validateTarget(process.value);
    HANDLE output = GetStdHandle(STD_OUTPUT_HANDLE);
    const auto targetType = GetFileType(output);
    if (targetType != FILE_TYPE_PIPE && targetType != FILE_TYPE_DISK) throw std::runtime_error("redirect PCM output to a pipe or file");
    AUDIOCLIENT_ACTIVATION_PARAMS params{};
    params.ActivationType = AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK;
    params.ProcessLoopbackParams.TargetProcessId = pid;
    params.ProcessLoopbackParams.ProcessLoopbackMode = PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE;
    PROPVARIANT input{};
    input.vt = VT_BLOB;
    input.blob.cbSize = sizeof(params);
    input.blob.pBlobData = reinterpret_cast<BYTE*>(&params);
    auto cb = Make<Activated>();
    if (!cb) throw std::bad_alloc();
    ComPtr<IActivateAudioInterfaceAsyncOperation> operation;
    check(ActivateAudioInterfaceAsync(VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK, __uuidof(IAudioClient),
          &input, cb.Get(), &operation), "process loopback activation");
    if (WaitForSingleObject(cb->done.value, 10000) != WAIT_OBJECT_0) throw std::runtime_error("activation timeout");
    check(cb->result, "process loopback result");
    auto audio = cb->audio;
    auto f = format();
    check(audio->Initialize(AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_LOOPBACK |
          AUDCLNT_STREAMFLAGS_EVENTCALLBACK | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM, 0, 0, &f, nullptr), "capture format");
    Handle samples(CreateEventW(nullptr, FALSE, FALSE, nullptr));
    check(audio->SetEventHandle(samples.value), "capture event");
    ComPtr<IAudioCaptureClient> capture;
    check(audio->GetService(IID_PPV_ARGS(&capture)), "capture service");
    if (WaitForSingleObject(process.value, 0) != WAIT_TIMEOUT) throw std::runtime_error("target already exited");
    std::unique_ptr<RouteWatch> route;
    if (cable) {
        checkRoute(cable);
        route = std::make_unique<RouteWatch>(cable);
    }
    check(audio->Start(), "start capture");
    std::fputs("READY\n", stderr); fflush(stderr);
    const auto start = GetTickCount64();
    HANDLE wait[] = {process.value, samples.value};
    std::vector<BYTE> silence;
    for (;;) {
        const auto elapsed = GetTickCount64() - start;
        if (duration && elapsed >= duration) break;
        const DWORD ms = duration ? static_cast<DWORD>(duration - elapsed) : INFINITE;
        const auto w = WaitForMultipleObjects(2, wait, FALSE, ms);
        if (w == WAIT_OBJECT_0 || w == WAIT_TIMEOUT) break;
        if (w != WAIT_OBJECT_0 + 1) throw std::runtime_error("capture event wait failed");
        UINT32 packet = 0;
        check(capture->GetNextPacketSize(&packet), "capture packet size");
        while (packet) {
            BYTE* data = nullptr; UINT32 frames = 0; DWORD flags = 0;
            check(capture->GetBuffer(&data, &frames, &flags, nullptr, nullptr), "read packet");
            const DWORD bytes = frames * f.nBlockAlign;
            if (flags & AUDCLNT_BUFFERFLAGS_SILENT) { silence.resize(bytes); data = silence.data(); }
            if (bytes && !data) throw std::runtime_error("empty capture buffer");
            writePcm(output, data, bytes);
            check(capture->ReleaseBuffer(frames), "release packet");
            check(capture->GetNextPacketSize(&packet), "capture packet size");
        }
    }
    check(audio->Stop(), "stop capture");
}

std::vector<BYTE> readPcm(HANDLE input) {
    const auto type = GetFileType(input);
    if (type != FILE_TYPE_PIPE && type != FILE_TYPE_DISK)
        throw std::runtime_error("redirect binary PCM to stdin or select a PCM file");
    std::vector<BYTE> pcm;
    BYTE chunk[32768];
    for (;;) {
        DWORD got = 0;
        if (!ReadFile(input, chunk, sizeof(chunk), &got, nullptr)) {
            if (type == FILE_TYPE_PIPE && GetLastError() == ERROR_BROKEN_PIPE) break;
            throw std::runtime_error("read PCM input failed");
        }
        if (!got) break;
        if (pcm.size() + got > maxPlayBytes) throw std::runtime_error("PCM input exceeds 5 minutes");
        pcm.insert(pcm.end(), chunk, chunk + got);
    }
    if (pcm.empty() || pcm.size() % 2) throw std::runtime_error("expected 16kHz mono s16le PCM");
    return pcm;
}

// Only collect what the renderer can consume. The pipe then gives the producer
// backpressure, and a pause between HTTP chunks never looks like end of audio.
bool receivePcm(HANDLE pipe, std::vector<BYTE>& pcm, size_t& total) {
    DWORD available = 0;
    if (!PeekNamedPipe(pipe, nullptr, 0, nullptr, &available, nullptr)) {
        if (GetLastError() == ERROR_BROKEN_PIPE) return true;
        throw std::runtime_error("inspect PCM stream failed");
    }
    if (!available) return false;
    constexpr DWORD maxStreamBytes = sampleRate * 2 * 120;
    if (available > maxStreamBytes - total) throw std::runtime_error("PCM stream exceeds two minutes");
    BYTE bytes[8192];
    DWORD got = 0;
    if (!ReadFile(pipe, bytes, std::min<DWORD>(available, sizeof(bytes)), &got, nullptr) || !got)
        throw std::runtime_error("read PCM stream failed");
    pcm.insert(pcm.end(), bytes, bytes + got);
    total += got;
    return false;
}

void play(const std::wstring& id, const wchar_t* path, bool streaming = false, bool prime = false) {
    std::vector<BYTE> pcm;
    HANDLE input = GetStdHandle(STD_INPUT_HANDLE);
    if (streaming) {
        if (GetFileType(input) != FILE_TYPE_PIPE) throw std::runtime_error("PCM stream requires a pipe");
    } else if (std::wstring(path) == L"-") pcm = readPcm(input);
    else {
        Handle file(CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr));
        if (GetFileType(file.value) != FILE_TYPE_DISK) throw std::runtime_error("expected regular PCM file");
        pcm = readPcm(file.value);
    }
    auto device = checkRoute(id);
    RouteWatch watch(id);
    ComPtr<IAudioClient> audio;
    check(device->Activate(__uuidof(IAudioClient), CLSCTX_ALL, nullptr,
          reinterpret_cast<void**>(audio.GetAddressOf())), "open selected cable");
    auto f = format();
    check(audio->Initialize(AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM |
          AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY | AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
          0, 0, &f, nullptr), "cable format");
    Handle ready(CreateEventW(nullptr, FALSE, FALSE, nullptr));
    check(audio->SetEventHandle(ready.value), "render event");
    ComPtr<IAudioRenderClient> render;
    check(audio->GetService(IID_PPV_ARGS(&render)), "cable service");
    UINT32 capacity = 0; check(audio->GetBufferSize(&capacity), "cable capacity");
    if (capacity == 0) throw std::runtime_error("empty cable buffer");
    size_t offset = 0;
    size_t total = 0;
    bool started = false;
    bool announced = false;
    bool eof = !streaming;
    ULONGLONG lastInput = GetTickCount64();
    for (;;) {
        if (!eof && pcm.size() - offset < 8192) {
            pcm.erase(pcm.begin(), pcm.begin() + offset);
            offset = 0;
            const size_t before = total;
            eof = receivePcm(input, pcm, total);
            if (total != before) lastInput = GetTickCount64();
            if (eof && (!total || total % 2)) throw std::runtime_error("expected 16kHz mono s16le PCM");
            if (!eof && GetTickCount64() - lastInput > (prime && !total ? 610000ULL : 20000ULL))
                throw std::runtime_error("PCM stream timed out");
        }
        UINT32 padding = 0; check(audio->GetCurrentPadding(&padding), "cable padding");
        if (eof && offset == pcm.size() && !padding) break;
        const UINT32 frames = static_cast<UINT32>(std::min<size_t>(capacity - padding, (pcm.size() - offset) / 2));
        if (frames) {
            BYTE* out = nullptr; check(render->GetBuffer(frames, &out), "cable buffer");
            memcpy(out, pcm.data() + offset, frames * 2);
            check(render->ReleaseBuffer(frames, 0), "write cable");
            offset += frames * 2;
        }
        const UINT32 silent = prime && !total ? capacity - padding : 0;
        if (silent) {
            BYTE* out = nullptr; check(render->GetBuffer(silent, &out), "prime cable buffer");
            check(render->ReleaseBuffer(silent, AUDCLNT_BUFFERFLAGS_SILENT), "prime cable");
        }
        if (!started && (frames || silent)) {
            check(audio->Start(), "start cable");
            started = true;
            if (prime) { std::fputs("PREROLL\n", stderr); fflush(stderr); }
        }
        if (frames && !announced) {
            announced = true;
            std::fputs("PLAYING\n", stderr); fflush(stderr);
        }
        if (!started) Sleep(8);
        else if (WaitForSingleObject(ready.value, 3000) != WAIT_OBJECT_0) throw std::runtime_error("cable stopped responding");
    }
    check(audio->Stop(), "stop cable");
    std::fputs("PLAYED\n", stderr); fflush(stderr);
}
}

int wmain(int argc, wchar_t** argv) {
    const HRESULT init = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    if (FAILED(init)) return 2;
    int result = 0;
    try {
        const std::wstring cmd = argc > 1 ? argv[1] : L"";
        if (cmd == L"list-cables" && argc == 2) {
            bool first = true; printf("[");
            for (const auto& ep : cables()) {
                printf("%s{\"id\":%s,\"name\":%s}", first ? "" : ",", jsonString(ep.id).c_str(), jsonString(ep.name).c_str()); first = false;
            }
            printf("]\n");
        } else if (cmd == L"capture" && (argc == 3 || argc == 4)) {
            capture(number(argv[2], MAXDWORD), argc == 4 ? number(argv[3], 86400000) : 0);
        } else if (cmd == L"check-route" && argc == 3) {
            checkRoute(argv[2]);
        } else if (cmd == L"wait-call-mic" && (argc == 5 || argc == 6)) {
            const DWORD timeout = number(argv[4], 15000);
            const bool ready = waitCallMic(argv[2], number(argv[3], MAXDWORD), timeout,
                                           argc == 6 ? number(argv[5], timeout) : 0);
            std::puts(ready ? "READY" : "NO_ACTIVE_MIC");
        } else if (cmd == L"capture-on-cable" && (argc == 4 || argc == 5)) {
            capture(number(argv[2], MAXDWORD), argc == 5 ? number(argv[4], 86400000) : 0, argv[3]);
        } else if (cmd == L"play" && argc == 4) {
            play(argv[2], argv[3]);
        } else if (cmd == L"play-stream" && argc == 3) {
            play(argv[2], L"-", true);
        } else if (cmd == L"play-first" && argc == 3) {
            play(argv[2], L"-", true, true);
        } else if (cmd == L"fixture-idle" && argc == 3) {
            Sleep(number(argv[2], 60000));
        } else if (cmd == L"fixture-open-cable-mic" && argc == 4) {
            fixtureOpenMic(argv[2], number(argv[3], 5000));
        } else if (cmd == L"fixture-default-cable" && argc == 4) {
            // Exercise the default-output comparison without changing Windows settings.
            requireSeparateOutput(activeCable(argv[2]), activeCable(argv[3]).device.Get());
        } else throw std::runtime_error("use list-cables | check-route ENDPOINT_ID | capture PID [milliseconds] | capture-on-cable PID ENDPOINT_ID [milliseconds] | play ENDPOINT_ID PCM_FILE_OR_DASH");
    } catch (const Failure& e) {
        fprintf(stderr, "%s: 0x%08lx\n", e.stage, static_cast<unsigned long>(e.result)); result = 2;
    } catch (const std::exception& e) {
        fprintf(stderr, "%s\n", e.what()); result = 2;
    }
    CoUninitialize();
    return result;
}
