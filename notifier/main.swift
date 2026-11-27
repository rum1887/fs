// fs-notify: macOS notifications for fs, as the app "fs".
//   fs-notify <title> <body> [subtitle] [url]   post one; clicking it opens <url> (your alert history)
// Launched with no arguments, it's macOS delivering a click: open that notification's link, then quit.
import AppKit
import UserNotifications

final class Delegate: NSObject, NSApplicationDelegate, UNUserNotificationCenterDelegate {
    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                                withCompletionHandler done: @escaping () -> Void) {
        if let s = response.notification.request.content.userInfo["url"] as? String, let url = URL(string: s) {
            NSWorkspace.shared.open(url)
        }
        done()
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { exit(0) }
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler show: @escaping (UNNotificationPresentationOptions) -> Void) {
        show([.banner, .list, .sound])
    }
}

let args = CommandLine.arguments
let app = NSApplication.shared
app.setActivationPolicy(.accessory)          // no Dock icon
let delegate = Delegate()
app.delegate = delegate
let center = UNUserNotificationCenter.current()
center.delegate = delegate

if args.count > 1 {
    let title = args[1], body = args.count > 2 ? args[2] : "", subtitle = args.count > 3 ? args[3] : ""
    let link = args.count > 4 ? args[4] : ""
    center.requestAuthorization(options: [.alert, .sound]) { granted, _ in
        guard granted else {
            FileHandle.standardError.write("fs-notify: notifications are off for fs (System Settings → Notifications → fs)\n".data(using: .utf8)!)
            exit(2)
        }
        let c = UNMutableNotificationContent()
        c.title = title; c.body = body; c.subtitle = subtitle; c.sound = .default
        if !link.isEmpty { c.userInfo = ["url": link] }
        center.add(UNNotificationRequest(identifier: UUID().uuidString, content: c, trigger: nil)) { error in
            if let error = error { FileHandle.standardError.write("fs-notify: \(error.localizedDescription)\n".data(using: .utf8)!); exit(3) }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { exit(0) }
        }
    }
} else {
    DispatchQueue.main.asyncAfter(deadline: .now() + 15) { exit(0) }   // launched for a click: handle it, then quit
}
app.run()
