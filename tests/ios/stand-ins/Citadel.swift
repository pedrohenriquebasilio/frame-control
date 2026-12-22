public enum SSHAuthenticationMethod {
    case password(String), key
    public static func passwordBased(username: String, password: String) -> Self { .password(password) }
    public static func ed25519(username: String, privateKey: String) -> Self { .key }
}
