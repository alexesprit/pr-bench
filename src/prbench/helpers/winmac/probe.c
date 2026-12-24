// SPDX-License-Identifier: GPL-3.0-or-later
// Windows side of a private Wine builtin. No title or WinMac entry points.
#include <windows.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#ifdef STUB
BOOL WINAPI DllMain(HINSTANCE self, DWORD reason, LPVOID reserved) { return TRUE; }
#else
typedef LONG (WINAPI *Query)(HANDLE, void *, int, void *, SIZE_T, SIZE_T *);
typedef LONG (WINAPI *Dispatch)(uint64_t, unsigned int, void *);
int main(int argc, char **argv) {
    if (argc != 3) return 1;
    HMODULE module = LoadLibraryA(argv[1]);
    if (!module) return 2;
    HMODULE nt = GetModuleHandleA("ntdll.dll");
    Query query = (Query)GetProcAddress(nt, "NtQueryVirtualMemory");
    Dispatch call = (Dispatch)GetProcAddress(nt, "__wine_unix_call");
    if (!call) {
        Dispatch *slot = (Dispatch *)GetProcAddress(nt, "__wine_unix_call_dispatcher");
        if (slot) call = *slot;
    }
    uint64_t handle = 0;
    if (!query || !call || query(GetCurrentProcess(), module, 1000, &handle, sizeof handle, NULL)
        || !handle) return 3; // MemoryWineUnixFuncs
    uint64_t token = strtoull(argv[2], NULL, 16), data[] = {token, 0};
    if (!token || call(handle, 0, data) || data[1] != token) return 4;
    printf("wine-metal4 completed %s\n", argv[2]);
    return 0;
}
#endif
