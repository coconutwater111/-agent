"""Provision local accounts without placing passwords in command arguments."""

import getpass
import sys

import auth
import data


def _read_new_password() -> str:
    password = getpass.getpass("新帳號密碼（至少 12 個字元）：")
    confirmation = getpass.getpass("再次輸入密碼：")
    if password != confirmation:
        raise ValueError("兩次輸入的密碼不一致。")
    auth.validate_password(password)
    return password


def bootstrap_admin() -> dict:
    if data.account_count("admin"):
        raise ValueError("已存在管理員帳號；bootstrap 僅可建立第一個管理員。")
    username = input("第一位管理員帳號：")
    password = _read_new_password()
    return auth.create_account(
        username, password, "admin", created_by="bootstrap",
        require_no_admin=True,
    )


def create_account_interactive() -> dict:
    administrator_name = input("管理員帳號：")
    account = data.get_account(administrator_name.strip().lower())
    administrator_password = getpass.getpass("管理員密碼：")
    if (
        account is None
        or not account["active"]
        or account["role"] != "admin"
        or not auth.verify_password(account["password_hash"], administrator_password)
    ):
        raise ValueError("管理員驗證失敗。")

    username = input("新帳號：")
    role = input("角色（clerk 或 teacher）：").strip().lower()
    if role not in {"clerk", "teacher"}:
        raise ValueError("此命令只建立 clerk 或 teacher；admin 需由管理員 API 管理。")
    person = input("收件人姓名（teacher 必填；clerk 留空）：").strip() or None
    password = _read_new_password()
    return auth.create_account(
        username, password, role, person, created_by=account["username"]
    )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["bootstrap-admin"]:
        operation = bootstrap_admin
        success = "已建立第一位管理員帳號。"
    elif args == ["create-account"]:
        operation = create_account_interactive
        success = "帳號已建立。"
    else:
        print(
            "用法：python manage_accounts.py {bootstrap-admin|create-account}",
            file=sys.stderr,
        )
        return 2
    try:
        operation()
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 1
    print(success)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
