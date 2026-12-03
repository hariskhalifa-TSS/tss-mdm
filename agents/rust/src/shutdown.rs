//! Catches Windows telling us the machine is going down, so the server hears about a
//! shutdown instead of just watching the device go quiet.
//!
//! This is a real top-level window that is simply never shown — *not* a message-only
//! (HWND_MESSAGE) window, because those are excluded from the WM_QUERYENDSESSION /
//! WM_ENDSESSION broadcast and would silently never fire.

use windows_sys::Win32::Foundation::{HWND, LPARAM, LRESULT, WPARAM};
use windows_sys::Win32::Graphics::Gdi::HBRUSH;
use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
use windows_sys::Win32::UI::WindowsAndMessaging::*;

/// lParam bit meaning "this is a logoff, not a whole-machine shutdown".
const ENDSESSION_LOGOFF: isize = 0x8000_0000u32 as isize;

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

unsafe extern "system" fn wndproc(hwnd: HWND, msg: u32, wp: WPARAM, lp: LPARAM) -> LRESULT {
    match msg {
        // Always agree. An MDM agent must never be the reason a shutdown hangs.
        WM_QUERYENDSESSION => 1,
        WM_ENDSESSION => {
            // wParam false means the shutdown was cancelled after all.
            if wp != 0 {
                let kind = if lp & ENDSESSION_LOGOFF != 0 { "logoff" } else { "shutdown" };
                crate::report_power_off(kind);
            }
            0
        }
        WM_DESTROY => {
            PostQuitMessage(0);
            0
        }
        _ => DefWindowProcW(hwnd, msg, wp, lp),
    }
}

/// Start the watcher on its own thread. Never panics and never blocks the caller:
/// if the window can't be created the agent just carries on without the beacon.
pub fn watch() {
    std::thread::spawn(|| unsafe {
        let instance = GetModuleHandleW(std::ptr::null());
        let class = wide("TssMdmShutdownWatcher");
        let wc = WNDCLASSW {
            style: 0,
            lpfnWndProc: Some(wndproc),
            cbClsExtra: 0,
            cbWndExtra: 0,
            hInstance: instance,
            hIcon: std::ptr::null_mut(),
            hCursor: std::ptr::null_mut(),
            hbrBackground: std::ptr::null_mut() as HBRUSH,
            lpszMenuName: std::ptr::null(),
            lpszClassName: class.as_ptr(),
        };
        if RegisterClassW(&wc) == 0 {
            return;
        }
        let hwnd = CreateWindowExW(
            0,
            class.as_ptr(),
            wide("TSS MDM Agent").as_ptr(),
            WS_OVERLAPPED, // created but never shown
            0, 0, 0, 0,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            instance,
            std::ptr::null(),
        );
        if hwnd.is_null() {
            return;
        }
        let mut msg: MSG = std::mem::zeroed();
        while GetMessageW(&mut msg, std::ptr::null_mut(), 0, 0) > 0 {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    });
}
