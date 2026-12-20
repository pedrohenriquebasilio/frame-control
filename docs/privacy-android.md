# Frame Control for Android: privacy

Frame Control connects to the Steam Frame address you enter. It has no Frame
Control account, ads, analytics, or crash-reporting service.

The app stores the Frame address, user name, and accepted SSH host key in its
private storage. It creates an SSH key for this phone; the private key is saved
encrypted with a key held by Android Keystore. The Developer Mode password is
used for pairing and is not saved. Android backup is disabled for the app.

The app copies its server bundle to the Frame and loads the shared page through
an SSH tunnel. The page can request Steam catalog data, artwork, and trailers;
the Frame or the phone's WebView may contact the corresponding services. Links
you open can leave the app for a browser or another installed app. Files
and folders you choose to upload go to the Frame. Frame Control does not
send those files to a developer-operated server. Images are saved in
`Pictures/Frame Control`. Other downloads go to `Downloads/Frame Control`
or a location you choose in Android's file picker. These files can remain on
your phone after you uninstall the app.

**Phone notifications** is off by default. If you enable it and pair the
separate KDE Connect app, that app can forward notifications and call details
over your local network to the Frame. KDE Connect requests notification access
and, for calls, phone permission. The Frame Control worker on the headset
keeps counts and the last error. It does not save notification text, caller
names or phone numbers. Anyone watching a stream or recording of the headset
may see those details. Choose **App name only** to hide them, or **Turn off**
to stop forwarding. You can also unpair the Frame in KDE Connect.

The app requests Internet access for the Frame connection. It requests
notification permission only when you use its local notification feature.
This lets Frame Control show alerts on your phone. It does not let Frame
Control read other apps' notifications.

Uninstalling removes the app's private data. To revoke this phone's access to
the Frame, remove its public-key line from `~/.ssh/authorized_keys` on the
Frame.
