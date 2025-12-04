# coding: utf-8

import json
import time
import traceback
import threading
from django.core.cache import cache
from sql.models import Users
from common.config import SysConfig

import logging
import requests
from django.core.cache import cache


logger = logging.getLogger("default")

def get_feishu_config():
    sys_config = SysConfig()
    return {
        "app_id": sys_config.get("feishu_app_id", ""),
        "app_secret": sys_config.get("feishu_app_secret", ""),
        "api_url": "https://open.feishu.cn/open-apis/contact/v3/users/batch_get_id?user_id_type=open_id"
    }


def get_feishu_access_token():
    # 优先获取缓存
    try:
        token = cache.get("feishu_access_token")
    except Exception as e:
        logger.error(f"获取飞书token缓存出错:{e}")
        token = None
    if token:
        return token
    # 请求飞书接口获取
    sys_config = SysConfig()
    app_id = sys_config.get("feishu_appid")
    app_secret = sys_config.get("feishu_app_secret")
    url = f"https://open.feishu.cn/open-apis/auth/v3/app_access_token/internal/"
    data = {"app_id": app_id, "app_secret": app_secret}
    resp = requests.post(url, json=data, timeout=5).json()
    # resp = requests.get(url, timeout=3).json()
    logger.info(f"获取飞书access_token信息成功:{resp}")
    if resp.get("code") == 0:
        access_token = resp.get("app_access_token")
        expires_in = resp.get("expire")
        cache.set("feishu_access_token", access_token, timeout=expires_in - 60)
        return access_token
    else:
        logger.error(f"获取飞书access_token出错:{resp}")
        return None

def get_feishu_open_id(email):
    """调用飞书接口，通过邮箱获取 OpenID"""
    access_token = get_feishu_access_token()
    if not access_token:
        logger.error("获取飞书 AccessToken 失败，无法查询 OpenID")
        return None

    config = get_feishu_config()
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {access_token}"
    }
    payload_data = {"emails": [email]}  # 确保是列表格式
    payload = json.dumps(payload_data, ensure_ascii=False)

    logger.info(f"调用飞书接口查询 OpenID：email={email}，payload={payload}")
    try:
        response = requests.post(config["api_url"], headers=headers, data=payload, timeout=10)
        logger.info(f"飞书接口响应：status_code={response.status_code}，body={response.text}")

        response.raise_for_status()
        result = response.json()
        if result.get("code") == 0:
            user_list = result.get("data", {}).get("user_list", [])
            open_ids = [user.get("user_id") for user in user_list if user.get("user_id")]
            return open_ids if open_ids else None
        else:
            logger.error(f"飞书接口业务错误：code={result.get('code')}, msg={result.get('msg')}")
            return None
    except requests.exceptions.HTTPError as e:
        logger.error(f"飞书接口 HTTP 错误：{str(e)}，响应体={response.text if 'response' in locals() else '无'}")
        return None
    except Exception as e:
        logger.error(f"调用飞书接口失败：{str(e)}")
        logger.error(traceback.format_exc())
        return None

def update_user_feishu_openid(username, email):
    """更新用户飞书 OpenID 到数据库（支持重试）"""
    email = email.strip()
    if not email or "@" not in email:
        logger.warning(f"用户[{username}]邮箱格式无效：{email}，跳过更新")
        return False

    # 最多重试 2 次（解决用户创建延迟问题）
    max_retries = 2
    user = None
    for retry in range(max_retries):
        try:
            user = Users.objects.get(username=username)
            break
        except Users.DoesNotExist:
            if retry < max_retries - 1:
                wait_time = retry + 1
                logger.warning(f"用户[{username}]暂未查询到，{wait_time}秒后重试（剩余{max_retries - retry - 1}次）")
                time.sleep(wait_time)
            else:
                logger.error(f"用户[{username}]不存在，无法更新飞书 OpenID")
                return False

    # 已存在 OpenID 则跳过
    if user.feishu_open_id:
        logger.info(f"用户[{username}]已存在飞书 OpenID：{user.feishu_open_id}，跳过更新")
        return True

    # 调用飞书接口获取 OpenID
    open_ids = get_feishu_open_id(email)
    if open_ids and len(open_ids) > 0:
        try:
            user.feishu_open_id = open_ids[0]
            user.save(update_fields=["feishu_open_id"])
            logger.info(f"成功更新用户[{username}]飞书 OpenID：{open_ids[0]}")
            message_content = (
                f"🎉 你的 Archery 账号已成功激活！\n"
                f"📌 用户名：{username}\n"
                f"👉 立即登录：https://db.robotees.tech\n"
                f"📞 如有问题，请联系管理员\n"
            )
            threading.Thread(
                target=send_feishu_message,
                args=(user.feishu_open_id, message_content),
                daemon=True
            ).start()

            return True
        except Exception as e:
            logger.error(f"更新用户[{username}]飞书 OpenID 失败：{str(e)}")
            logger.error(traceback.format_exc())
    else:
        logger.warning(f"未查询到用户[{username}]（邮箱：{email}）对应的飞书 OpenID")
    return False

def send_feishu_message(open_id, content):
    """
    给飞书用户发送文本消息
    :param open_id: 飞书用户 OpenID（已获取）
    :param content: 消息内容（字符串）
    :return: 是否发送成功
    """
    # 获取飞书 AccessToken（复用已有逻辑）
    access_token = get_feishu_access_token()
    if not access_token:
        logger.error("获取飞书 AccessToken 失败，无法发送消息")
        return False

    # 飞书发送消息接口（个人文本消息）
    url = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=open_id"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {access_token}"
    }

    # 消息体格式（飞书要求的标准格式）
    payload = json.dumps({
        "receive_id": open_id,          # 接收者 OpenID
        "msg_type": "text",             # 消息类型：文本
        "content": json.dumps({         # 消息内容（需二次 JSON 序列化）
            "text": content
        })
    })

    logger.info(f"给飞书用户[OpenID:{open_id}]发送消息：{content}")
    try:
        response = requests.post(url, headers=headers, data=payload, timeout=10)

        logger.info(f"requsts mes：headers={headers}，data={payload}")

        logger.info(f"飞书消息接口响应：status_code={response.status_code}，body={response.text}")

        response.raise_for_status()
        result = response.json()
        if result.get("code") == 0:
            logger.info(f"飞书消息发送成功：OpenID={open_id}")
            return True
        else:
            logger.error(f"飞书消息发送失败（业务错误）：code={result.get('code')}，msg={result.get('msg')}")
            return False
    except requests.exceptions.HTTPError as e:
        logger.error(f"飞书消息接口 HTTP 错误：{str(e)}，响应体={response.text if 'response' in locals() else '无'}")
        return False
    except Exception as e:
        logger.error(f"发送飞书消息失败：{str(e)}")
        logger.error(traceback.format_exc())
        return False
