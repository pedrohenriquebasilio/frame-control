@MainActor public final class UIDevice {
    public enum Idiom { case pad, phone }
    public static let current = UIDevice()
    public var userInterfaceIdiom: Idiom { .phone }
}
@MainActor public final class UIApplication {
    public enum State { case active, inactive, background }
    public static let shared = UIApplication()
    public var applicationState: State { .active }
}
