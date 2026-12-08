import sqlite3
import json
import time
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.action_chains import ActionChains
import logging
import os
import re
import argparse
from urllib.parse import quote
from captcha_handler import CaptchaHandler
from pathlib import Path
import shutil
from site_http import SiteHttpClient, bt0_search

# 配置日志
os.makedirs("/tmp/log", exist_ok=True)
logging.basicConfig(
    level=logging.INFO,  # 设置日志级别为 INFO
    format="%(asctime)s - %(levelname)s - %(message)s",  # 设置日志格式
    handlers=[
        logging.FileHandler("/tmp/log/movie_tvshow_bt0.log", mode='w'),  # 输出到文件
        logging.StreamHandler()  # 输出到控制台
    ]
)

class MediaIndexer:
    def __init__(self, db_path=None, instance_id=None):
        self.db_path = db_path
        self.driver = None
        self.config = {}
        self.instance_id = instance_id
        if not self.db_path:
            self.db_path = os.environ.get("DB_PATH") or os.environ.get("DATABASE") or '/config/data.db'
        # 如果有实例ID，修改日志文件路径以避免冲突
        if instance_id:
            logging.getLogger().handlers.clear()
            logging.basicConfig(
                level=logging.INFO,
                format=f"%(asctime)s - %(levelname)s - INST - {instance_id} - %(message)s",
                handlers=[
                    logging.FileHandler(f"/tmp/log/movie_tvshow_bt0_inst_{instance_id}.log", mode='w'),
                    logging.StreamHandler()
                ]
            )

    def setup_webdriver(self):
        if hasattr(self, 'driver') and self.driver is not None:
            logging.info("WebDriver已经初始化，无需重复初始化")
            return
        options = Options()
        options.add_argument('--headless=new')  # 使用新版无头模式
        options.add_argument('--no-sandbox')
        options.add_argument('--disable-dev-shm-usage')
        options.add_argument('--window-size=1920x1080')
        options.add_argument('--disable-gpu')
        options.add_argument('--disable-extensions')
        options.add_argument('--disable-background-timer-throttling')  # 禁用后台定时器节流
        options.add_argument('--disable-renderer-backgrounding')       # 禁用渲染器后台运行
        options.add_argument('--disable-features=VizDisplayCompositor') # 禁用Viz显示合成器
        # 更强的反检测措施
        options.add_argument('--disable-blink-features=AutomationControlled')
        options.add_experimental_option("excludeSwitches", ["enable-automation"])
        options.add_experimental_option('useAutomationExtension', False)
        options.add_argument('--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.6943.90 Safari/537.36')
        # 忽略SSL证书错误
        options.add_argument('--ignore-certificate-errors')
        options.add_argument('--allow-insecure-localhost')
        options.add_argument('--ignore-ssl-errors')
        # 设置页面加载策略为急切模式
        options.page_load_strategy = 'eager'
        # 设置浏览器语言为中文
        options.add_argument('--lang=zh-CN')
        # 设置用户配置文件缓存目录，添加实例ID以避免冲突
        user_data_dir = '/app/ChromeCache/user-data-dir'
        if self.instance_id:
            user_data_dir = f'/app/ChromeCache/user-data-dir-inst-{self.instance_id}'
        try:
            os.makedirs(user_data_dir, exist_ok=True)
        except Exception:
            pass
        options.add_argument(f'--user-data-dir={user_data_dir}')
        # 设置磁盘缓存目录，添加实例ID以避免冲突
        disk_cache_dir = "/app/ChromeCache/disk-cache-dir"
        if self.instance_id:
            disk_cache_dir = f"/app/ChromeCache/disk-cache-dir-inst-{self.instance_id}"
        try:
            os.makedirs(disk_cache_dir, exist_ok=True)
        except Exception:
            pass
        options.add_argument(f"--disk-cache-dir={disk_cache_dir}")
        
        # 设置默认下载目录
        prefs = {
            "download.default_directory": "/Torrent",
            "download.prompt_for_download": False,
            "download.directory_upgrade": True,
            "safebrowsing.enabled": True,
            "intl.accept_languages": "zh-CN",
            "profile.managed_default_content_settings.images": 1
        }
        options.add_experimental_option("prefs", prefs)

        # 指定 chromedriver 的路径（优先环境变量/系统设置；Docker/Linux 再用默认路径）
        configured_driver_path = ""
        try:
            configured_driver_path = (self.config.get("chromedriver_path") or "").strip()
        except Exception:
            configured_driver_path = ""
        driver_path = os.environ.get("CHROMEDRIVER_PATH") or configured_driver_path or "/usr/lib/chromium/chromedriver"
        service = Service(executable_path=driver_path) if driver_path and os.path.exists(driver_path) else None
        
        try:
            if service is not None:
                self.driver = webdriver.Chrome(service=service, options=options)
            else:
                try:
                    self.driver = webdriver.Chrome(options=options)
                except Exception as e:
                    # Selenium Manager 在部分网络/代理环境下会失败或缓存到不匹配的驱动
                    msg = str(e)
                    if ("only supports Chrome version" in msg) or ("error decoding response body" in msg) or ("Unable to obtain driver" in msg):
                        try:
                            cache_root = Path.home() / ".cache" / "selenium"
                            shutil.rmtree(cache_root / "chromedriver", ignore_errors=True)
                            try:
                                (cache_root / "se-metadata.json").unlink(missing_ok=True)
                            except Exception:
                                pass
                            self.driver = webdriver.Chrome(options=options)
                        except Exception:
                            logging.warning("Selenium Manager获取驱动失败，尝试使用PATH中的chromedriver")
                            self.driver = webdriver.Chrome(service=Service(), options=options)
                    else:
                        raise
            logging.info("WebDriver初始化完成")
        except Exception as e:
            logging.error(f"WebDriver初始化失败: {e}")
            raise

    def load_config(self):
        """从数据库中加载配置"""
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute('SELECT OPTION, VALUE FROM CONFIG')
                config_items = cursor.fetchall()
                self.config = {option: value for option, value in config_items}
            
            logging.debug("加载配置文件成功")
            return self.config
        except sqlite3.Error as e:
            logging.error(f"数据库加载配置错误: {e}")
            exit(0)

    def site_captcha(self, url):
        """
        使用 CaptchaHandler 统一处理所有类型的验证码
        """
        try:
            # 创建 CaptchaHandler 实例
            ocr_api_key = self.config.get("ocr_api_key", "")
            captcha_handler = CaptchaHandler(self.driver, ocr_api_key)
            
            # 使用 CaptchaHandler 处理验证码
            captcha_handler.handle_captcha(url)
            
        except Exception as e:
            logging.error(f"验证码处理失败: {e}")
            logging.info("由于验证码处理失败，程序将正常退出")
            self.driver.quit()
            exit(1)

    def remove_blur_and_disable_styles(self):
        try:
            elements = self.driver.find_elements(By.XPATH, "//*[@style]")
            for element in elements:
                self.driver.execute_script("""
                    const style = arguments[0].style;
                    style.removeProperty('filter');
                    style.removeProperty('pointer-events');
                    style.removeProperty('user-select');
                """, element)
            logging.debug("已移除包含 blur、pointer-events、user-select 的样式")
        except Exception as e:
            logging.warning(f"样式移除过程中发生错误: {e}")

    def remove_vip_gate_overlay(self):
        try:
            vip_element = self.driver.find_element(By.CLASS_NAME, "vip-gate-overlay")
            self.driver.execute_script("arguments[0].remove();", vip_element)
            logging.debug("已删除 vip-gate-overlay 元素")
        except Exception as e:
            logging.warning(f"未找到 vip-gate-overlay 元素或删除失败: {e}")

    def extract_movie_info(self):
        """从数据库读取订阅电影信息"""
        all_movie_info = []
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute('SELECT title, year FROM MISS_MOVIES')
                movies = cursor.fetchall()
                for title, year in movies:
                    all_movie_info.append({
                        "标题": title,
                        "年份": year
                    })
            logging.debug("读取订阅电影信息完成")
            return all_movie_info
        except Exception as e:
            logging.error(f"提取电影信息时发生错误: {e}")
            return []
    
    def extract_tv_info(self):
        """从数据库读取订阅的电视节目信息和缺失的集数信息"""
        all_tv_info = []
        
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            
            # 读取订阅的电视节目信息和缺失的集数信息
            cursor.execute('SELECT title, year, season, missing_episodes FROM MISS_TVS')
            tvs = cursor.fetchall()
            
            for title, year, season, missing_episodes in tvs:
                # 确保 year 和 season 是字符串类型
                if isinstance(year, int):
                    year = str(year)  # 将整数转换为字符串
                if isinstance(season, int):
                    season = str(season)  # 将整数转换为字符串
                
                # 将缺失的集数字符串转换为列表
                missing_episodes_list = [episode.strip() for episode in missing_episodes.split(',')] if missing_episodes else []
                
                all_tv_info.append({
                    "剧集": title,
                    "年份": year,
                    "季": season,
                    "缺失集数": missing_episodes_list
                })
        
        logging.debug("读取订阅电视节目信息和缺失的集数信息完成")
        return all_tv_info    

    def normalize_title_for_matching(self, title):
        """
        标准化标题用于匹配比较
        移除多余空格并将所有空白字符标准化
        """
        if not title:
            return ""
        # 移除首尾空格并标准化内部空格
        normalized = re.sub(r'\s+', ' ', title.strip())
        return normalized

    def is_title_match(self, db_title, page_title):
        """
        改进的标题匹配函数，支持更灵活的匹配规则
        """
        # 标准化所有标题
        clean_db_title = self.normalize_title_for_matching(db_title)
        clean_page_title = self.normalize_title_for_matching(page_title)
        
        # 创建无空格版本用于额外匹配
        no_space_db = clean_db_title.replace(' ', '')
        no_space_page = clean_page_title.replace(' ', '')
        
        # 检查基本匹配条件
        basic_match = (
            clean_db_title == clean_page_title or
            clean_page_title.startswith(clean_db_title) or
            clean_db_title.startswith(clean_page_title)
        )
        
        # 无空格匹配条件
        no_space_match = (
            no_space_db == no_space_page or
            no_space_page.startswith(no_space_db) or
            no_space_db.startswith(no_space_page)
        )
        
        return basic_match or no_space_match

    def _http_resource_title(self, candidate):
        """将 API 条目中的附加信息补进资源标题，供现有解析逻辑使用"""
        title = str(candidate.get("title", "")).strip()
        source_item = candidate.get("source_item") or {}
        extras = []
        for key in ("episodes", "ejs", "zqxd"):
            value = source_item.get(key)
            if value:
                value = str(value).strip()
                if value and value not in title:
                    extras.append(value)
        if extras:
            title = f"{title} {' '.join(extras)}".strip()
        return title

    def _search_movie_http(self, client, base_url, all_movie_info):
        """通过 BT0 API 搜索电影并建立索引，全部处理成功返回 True"""
        preferred_resolution = self.config.get('preferred_resolution', "未知分辨率")
        fallback_resolution = self.config.get('fallback_resolution', "未知分辨率")
        exclude_keywords_str = self.config.get("resources_exclude_keywords", "")
        exclude_keywords = [kw.strip() for kw in exclude_keywords_str.split(',') if kw.strip()] if exclude_keywords_str else []
        all_success = True

        for item in all_movie_info:
            logging.info(f"HTTP 搜索电影: {item['标题']} 年份: {item['年份']}")
            try:
                candidates = bt0_search(client, base_url, item['标题'], 'movie')
            except Exception as e:
                logging.warning(f"HTTP 搜索电影失败: {item['标题']}, 错误: {e}")
                all_success = False
                continue
            if not candidates:
                logging.info(f"HTTP 未返回电影候选结果: {item['标题']}")
                all_success = False
                continue

            categorized_results = {
                "首选分辨率": [],
                "备选分辨率": [],
                "其他分辨率": []
            }
            matched = False
            expected_year = str(item['年份']).strip()
            for candidate in candidates:
                candidate_title = str(candidate.get("title", ""))
                candidate_year = str(candidate.get("year", "")).strip()
                if not (self.is_title_match(item['标题'], candidate_title) and expected_year == candidate_year):
                    continue
                matched = True

                resource_title = self._http_resource_title(candidate)
                resource_link = candidate.get("link", "")
                logging.debug(f"HTTP 资源标题: {resource_title}, 链接: {resource_link}")

                # 检查是否包含排除关键词
                if any(keyword.strip() in resource_title for keyword in exclude_keywords):
                    logging.debug(f"跳过包含排除关键词的资源: {resource_title}")
                    continue

                # 提取详细信息
                details = self.extract_details_movie(resource_title)
                resolution = details["resolution"]
                logging.debug(f"解析出的分辨率: {resolution}, 详细信息: {details}")

                result = {
                    "title": resource_title,
                    "link": resource_link,
                    "resolution": resolution,
                    "audio_tracks": details["audio_tracks"],
                    "subtitles": details["subtitles"],
                    "size": details.get("size", "未知大小")
                }
                # 分类资源
                if resolution == preferred_resolution:
                    categorized_results["首选分辨率"].append(result)
                elif resolution == fallback_resolution:
                    categorized_results["备选分辨率"].append(result)
                else:
                    categorized_results["其他分辨率"].append(result)

            if not matched:
                logging.info(f"HTTP 未找到匹配的电影: {item['标题']} ({item['年份']})")
                all_success = False
                continue
            if not any(categorized_results.values()):
                logging.info(f"HTTP 电影匹配成功但没有可用资源: {item['标题']} ({item['年份']})")
                all_success = False
                continue

            logging.debug(f"分类结果: {categorized_results}")
            self.save_results_to_json(
                title=item['标题'],
                year=item['年份'],
                categorized_results=categorized_results
            )

        return all_success

    def _search_tvshow_http(self, client, base_url, all_tv_info):
        """通过 BT0 API 搜索电视节目并建立索引，全部处理成功返回 True"""
        preferred_resolution = self.config.get('preferred_resolution', "未知分辨率")
        fallback_resolution = self.config.get('fallback_resolution', "未知分辨率")
        exclude_keywords_str = self.config.get("resources_exclude_keywords", "")
        exclude_keywords = [kw.strip() for kw in exclude_keywords_str.split(',') if kw.strip()] if exclude_keywords_str else []
        all_success = True

        for item in all_tv_info:
            logging.info(f"HTTP 搜索电视节目: {item['剧集']} 年份: {item['年份']} 季: {item['季']}")
            try:
                candidates = bt0_search(client, base_url, item['剧集'], 'tv')
            except Exception as e:
                logging.warning(f"HTTP 搜索电视节目失败: {item['剧集']}, 错误: {e}")
                all_success = False
                continue
            if not candidates:
                logging.info(f"HTTP 未返回电视节目候选结果: {item['剧集']}")
                all_success = False
                continue

            categorized_results = {
                "首选分辨率": {
                    "单集": [],
                    "集数范围": [],
                    "全集": []
                },
                "备选分辨率": {
                    "单集": [],
                    "集数范围": [],
                    "全集": []
                },
                "其他分辨率": {
                    "单集": [],
                    "集数范围": [],
                    "全集": []
                }
            }
            matched = False
            expected_year = str(item['年份']).strip()
            for candidate in candidates:
                candidate_title = str(candidate.get("title", ""))
                cleaned_candidate_title = self._clean_tv_title(candidate_title)
                candidate_year = str(candidate.get("year", "")).strip()
                if not (self.is_title_match(item['剧集'], cleaned_candidate_title) and expected_year == candidate_year):
                    continue
                matched = True

                resource_title = self._http_resource_title(candidate)
                resource_link = candidate.get("link", "")
                logging.debug(f"HTTP 资源标题: {resource_title}, 链接: {resource_link}")

                # 检查是否包含排除关键词
                if any(keyword.strip() in resource_title for keyword in exclude_keywords):
                    logging.debug(f"跳过包含排除关键词的资源: {resource_title}")
                    continue

                # 提取详细信息
                details = self.extract_details_tvshow(resource_title)
                resolution = details["resolution"]
                episode_type = details["episode_type"]
                logging.debug(f"解析出的分辨率: {resolution}, 类型: {episode_type}, 详细信息: {details}")

                # 如果集数类型为未知，跳过该结果
                if episode_type == "未知集数":
                    logging.warning(f"跳过未知集数的资源: {resource_title}")
                    continue

                result = {
                    "title": resource_title,
                    "link": resource_link,
                    "resolution": resolution,
                    "start_episode": details["start_episode"],
                    "end_episode": details["end_episode"],
                    "size": details.get("size", "未知大小")
                }
                # 根据分辨率和类型分类
                categorized_results["首选分辨率" if resolution == preferred_resolution
                                    else "备选分辨率" if resolution == fallback_resolution
                                    else "其他分辨率"][episode_type].append(result)

            if not matched:
                logging.info(f"HTTP 未找到匹配的电视节目: {item['剧集']} ({item['年份']})")
                all_success = False
                continue
            if not any(any(group.values()) for group in categorized_results.values()):
                logging.info(f"HTTP 电视节目匹配成功但没有可用资源: {item['剧集']} ({item['年份']})")
                all_success = False
                continue

            logging.debug(f"分类结果: {categorized_results}")
            self.save_results_to_json(
                title=item['剧集'],
                year=item['年份'],
                categorized_results=categorized_results,
                season=item['季']
            )

        return all_success

    def http_index_movies(self, all_movie_info):
        """纯 HTTP 索引电影快速路径；失败时抛出异常，由调用方回退 Selenium"""
        base_url = self.config.get("bt0_base_url", "")
        if not base_url:
            raise ValueError("bt0_base_url 未配置，无法使用 HTTP 快速路径")
        client = SiteHttpClient(self.config, 'bt0')
        if not self._search_movie_http(client, base_url, all_movie_info):
            raise ValueError("电影 HTTP 索引未完全命中")
        logging.info("HTTP 快速路径电影索引完成")
        return True

    def http_index_tvshows(self, all_tv_info):
        """纯 HTTP 索引电视节目快速路径；失败时抛出异常，由调用方回退 Selenium"""
        base_url = self.config.get("bt0_base_url", "")
        if not base_url:
            raise ValueError("bt0_base_url 未配置，无法使用 HTTP 快速路径")
        client = SiteHttpClient(self.config, 'bt0')
        if not self._search_tvshow_http(client, base_url, all_tv_info):
            raise ValueError("电视节目 HTTP 索引未完全命中")
        logging.info("HTTP 快速路径电视节目索引完成")
        return True

    def try_http_index(self, bt0_base_url, all_movie_info, all_tv_info):
        """尝试 HTTP/API 快速路径；返回 False 表示调用方应回退 Selenium"""
        if not bt0_base_url:
            logging.warning("未配置 bt0_base_url，跳过 HTTP 快速路径")
            return False
        try:
            if all_movie_info:
                self.http_index_movies(all_movie_info)
            if all_tv_info:
                self.http_index_tvshows(all_tv_info)
            logging.info("HTTP 快速路径索引完成")
            return True
        except Exception as e:
            logging.warning(f"HTTP 快速路径异常，回退 Selenium 索引: {e}")
            return False

    def search_movie(self, search_url, all_movie_info):
        """搜索电影并保存索引"""
        for item in all_movie_info:
            logging.info(f"开始搜索电影: {item['标题']}  年份: {item['年份']}")
            search_query = quote(item['标题'])
            full_search_url = f"{search_url}{search_query}"
            try:
                # 使用新的验证码处理方法
                self.site_captcha(full_search_url)
                self.driver.get(full_search_url)
                logging.debug(f"访问搜索URL: {full_search_url}")
            except Exception as e:
                logging.error(f"无法访问搜索页面: {full_search_url}，错误: {e}")
                logging.info("跳过当前搜索项，继续执行下一个媒体搜索")
                continue
            try:
                # 等待搜索结果加载
                WebDriverWait(self.driver, 15).until(
                    EC.presence_of_element_located((By.CLASS_NAME, "card-title"))
                )
                video_cards = self.driver.find_elements(By.CLASS_NAME, "video-card")
                logging.debug(f"找到 {len(video_cards)} 个视频卡片")
                found_match = False  # 标记是否找到匹配的卡片
                for card in video_cards:
                    try:
                        # 模拟鼠标悬停在视频卡片上
                        actions = ActionChains(self.driver)
                        actions.move_to_element(card).perform()
                        logging.debug("鼠标悬停在视频卡片上，激活 hover 效果")

                        # 判断视频卡片类型
                        is_tv = self._is_tv_card(card)
                        
                        # 如果是TV类型卡片，则跳过电影搜索
                        if is_tv:
                            logging.debug(f"检测到TV类型卡片，跳过电影搜索: {card.find_element(By.CLASS_NAME, 'card-title').text}")
                            continue

                        # 从悬停卡片中提取标题和年份信息
                        try:
                            hover_overlay = card.find_element(By.CLASS_NAME, "card-hover-overlay")
                            hover_title = hover_overlay.find_element(By.CLASS_NAME, "overlay-title").text
                            hover_year = hover_overlay.find_element(By.CSS_SELECTOR, ".overlay-meta span").text
                        except Exception as e:
                            logging.warning(f"提取悬停信息时出错: {e}")
                            continue

                        logging.debug(f"悬停提取的标题: {hover_title}, 年份: {hover_year}")

                        # 检查标题和年份是否与搜索匹配
                        if self.is_title_match(item['标题'], hover_title) and str(item['年份']) == hover_year:
                            logging.info(f"找到匹配的电影卡片: {hover_title} ({hover_year})")
                            found_match = True  # 找到匹配的卡片
                            
                            # 使用 ActionChains 模拟点击操作
                            actions = ActionChains(self.driver)
                            actions.move_to_element(card).click().perform()
                            logging.info("成功点击匹配的电影卡片")

                            # 切换到新标签页
                            WebDriverWait(self.driver, 15).until(
                                lambda d: len(d.window_handles) > 1
                            )
                            self.driver.switch_to.window(self.driver.window_handles[-1])
                            logging.debug("切换到新标签页")

                            # 等待影片详细信息页面加载完成
                            try:
                                WebDriverWait(self.driver, 15).until(
                                    EC.presence_of_element_located((By.CLASS_NAME, "resource-item-title"))
                                )
                                logging.info("成功进入影片详细信息页面")
                                self.remove_blur_and_disable_styles()
                                self.remove_vip_gate_overlay()
                            except TimeoutException:
                                logging.error("影片详细信息页面加载超时")
                                self.driver.close()  # 关闭新标签页
                                self.driver.switch_to.window(self.driver.window_handles[0])  # 切回原标签页
                                continue
                            
                            # 获取所有分页的资源列表
                            categorized_results = {
                                "首选分辨率": [],
                                "备选分辨率": [],
                                "其他分辨率": []
                            }
                            
                            # 获取配置中的首选和备选分辨率
                            preferred_resolution = self.config.get('preferred_resolution', "未知分辨率")
                            fallback_resolution = self.config.get('fallback_resolution', "未知分辨率")
                            exclude_keywords_str = self.config.get("resources_exclude_keywords", "")
                            exclude_keywords = [kw.strip() for kw in exclude_keywords_str.split(',') if kw.strip()] if exclude_keywords_str else []

                            # 处理所有分页
                            page = 1
                            while True:
                                logging.info(f"正在处理第 {page} 页资源")
                                self.remove_blur_and_disable_styles()
                                
                                # 获取当前页的资源列表
                                try:
                                    resource_items = self._get_resource_items_with_retry()
                                    logging.info(f"第 {page} 页找到 {len(resource_items)} 个资源项")
                                except TimeoutException:
                                    logging.error(f"第 {page} 页资源加载超时")
                                    break
                                
                                filtered_resources = []  # 用于存储过滤后的资源项

                                for i in range(len(resource_items)):
                                    try:
                                        # 重新获取当前资源项以避免stale element异常
                                        current_resource = self._get_resource_item_with_retry(i)
                                        if not current_resource:
                                            continue
                                        
                                        # 提取资源标题
                                        resource_title_elem = current_resource.find_element(By.CLASS_NAME, "text-wrapper")
                                        resource_title = resource_title_elem.text
                                        resource_link = current_resource.find_element(By.CLASS_NAME, "detail-link").get_attribute("href")
                                        logging.debug(f"资源标题: {resource_title}, 链接: {resource_link}")
                                        
                                        # 检查是否包含排除关键词
                                        if any(keyword.strip() in resource_title for keyword in exclude_keywords):
                                            logging.debug(f"跳过包含排除关键词的资源: {resource_title}")
                                            continue
                                        
                                        # 添加到过滤后的资源列表
                                        filtered_resources.append(current_resource)

                                        # 提取详细信息
                                        details = self.extract_details_movie(resource_title, current_resource)
                                        resolution = details["resolution"]
                                        logging.debug(f"解析出的分辨率: {resolution}, 详细信息: {details}")
                                        
                                        # 分类资源
                                        if resolution == preferred_resolution:
                                            categorized_results["首选分辨率"].append({
                                                "title": resource_title,
                                                "link": resource_link,
                                                "resolution": resolution,
                                                "audio_tracks": details["audio_tracks"],
                                                "subtitles": details["subtitles"],
                                                "size": details.get("size", "未知大小")
                                            })
                                        elif resolution == fallback_resolution:
                                            categorized_results["备选分辨率"].append({
                                                "title": resource_title,
                                                "link": resource_link,
                                                "resolution": resolution,
                                                "audio_tracks": details["audio_tracks"],
                                                "subtitles": details["subtitles"],
                                                "size": details.get("size", "未知大小")
                                            })
                                        else:
                                            categorized_results["其他分辨率"].append({
                                                "title": resource_title,
                                                "link": resource_link,
                                                "resolution": resolution,
                                                "audio_tracks": details["audio_tracks"],
                                                "subtitles": details["subtitles"],
                                                "size": details.get("size", "未知大小")
                                            })
                                    except Exception as e:
                                        logging.warning(f"解析资源项时出错: {e}")
                                        continue
                                
                                logging.info(f"第 {page} 页过滤后剩余 {len(filtered_resources)} 个资源项")
                                
                                # 检查是否有下一页
                                try:
                                    next_button = self.driver.find_element(By.CSS_SELECTOR, ".page-btn.next-btn")
                                    if next_button.is_enabled():
                                        # 点击下一页
                                        self.driver.execute_script("arguments[0].click();", next_button)
                                        logging.info("点击下一页按钮")
                                        # 等待新页面加载
                                        WebDriverWait(self.driver, 10).until(
                                            EC.presence_of_element_located((By.CLASS_NAME, "resource-item-card-modern"))
                                        )
                                        page += 1
                                    else:
                                        logging.info("已到达最后一页")
                                        break
                                except Exception as e:
                                    logging.info("没有找到下一页按钮或已到达最后一页")
                                    break
                            
                            # 保存结果到 JSON 文件
                            logging.debug(f"分类结果: {categorized_results}")
                            self.save_results_to_json(
                                title=item['标题'],
                                year=item['年份'],
                                categorized_results=categorized_results
                            )

                            # 关闭新标签页并切回原标签页
                            self.driver.close()
                            self.driver.switch_to.window(self.driver.window_handles[0])
                            break  # 找到匹配的卡片后退出循环
                    except Exception as e:
                        logging.warning(f"解析影片信息时出错: {e}")
                if not found_match:
                    logging.info(f"未找到匹配的电影卡片: {item['标题']} ({item['年份']})")
            except TimeoutException:
                logging.error("搜索结果为空或加载超时")
            except Exception as e:
                logging.error(f"搜索过程中出错: {e}")

    def search_tvshow(self, search_url, all_tv_info):
        """搜索电视节目并保存索引"""
        # 关闭浏览器多余的标签页只保留当前标签页
        if len(self.driver.window_handles) > 1:
            for handle in self.driver.window_handles[1:]:
                self.driver.switch_to.window(handle)
                self.driver.close()
            self.driver.switch_to.window(self.driver.window_handles[0])
            logging.debug("关闭多余的标签页，只保留当前标签页")
        for item in all_tv_info:
            logging.info(f"开始搜索电视节目: {item['剧集']} 年份: {item['年份']} 季: {item['季']}")
            search_query = quote(item['剧集'])
            full_search_url = f"{search_url}{search_query}"
            try:
                # 使用新的验证码处理方法
                self.site_captcha(full_search_url)
                self.driver.get(full_search_url)
                logging.debug(f"访问搜索URL: {full_search_url}")
            except Exception as e:
                logging.error(f"无法访问搜索页面: {full_search_url}，错误: {e}")
                logging.info("跳过当前搜索项，继续执行下一个媒体搜索")
                continue
            try:
                # 等待搜索结果加载
                WebDriverWait(self.driver, 15).until(
                    EC.presence_of_element_located((By.CLASS_NAME, "card-title"))
                )
                video_cards = self.driver.find_elements(By.CLASS_NAME, "video-card")
                logging.debug(f"找到 {len(video_cards)} 个视频卡片")
                found_match = False  # 标记是否找到匹配的卡片
                for card in video_cards:
                    try:
                        # 模拟鼠标悬停在视频卡片上
                        actions = ActionChains(self.driver)
                        actions.move_to_element(card).perform()
                        logging.debug("鼠标悬停在视频卡片上，激活 hover 效果")

                        # 判断视频卡片类型
                        is_tv = self._is_tv_card(card)
                        
                        # 如果不是TV类型卡片，则跳过电视节目搜索
                        if not is_tv:
                            logging.debug(f"检测到电影类型卡片，跳过电视节目搜索: {card.find_element(By.CLASS_NAME, 'card-title').text}")
                            continue

                        # 从悬停卡片中提取标题和年份信息
                        try:
                            hover_overlay = card.find_element(By.CLASS_NAME, "card-hover-overlay")
                            hover_title = hover_overlay.find_element(By.CLASS_NAME, "overlay-title").text
                            hover_year = hover_overlay.find_element(By.CSS_SELECTOR, ".overlay-meta span").text
                        except Exception as e:
                            logging.warning(f"提取悬停信息时出错: {e}")
                            continue

                        # 清理电视节目标题，移除季相关字样
                        cleaned_hover_title = self._clean_tv_title(hover_title)
                        logging.debug(f"原始标题: {hover_title}, 清理后标题: {cleaned_hover_title}, 年份: {hover_year}")

                        # 检查标题和年份是否与搜索匹配
                        if self.is_title_match(item['剧集'], cleaned_hover_title) and str(item['年份']) == hover_year:
                            logging.info(f"找到匹配的电视节目卡片: {hover_title} ({hover_year})")
                            found_match = True  # 找到匹配的卡片

                            # 使用 ActionChains 模拟点击操作
                            actions = ActionChains(self.driver)
                            actions.move_to_element(card).click().perform()
                            logging.info("成功点击匹配的电视节目卡片")

                            # 切换到新标签页
                            WebDriverWait(self.driver, 15).until(
                                lambda d: len(d.window_handles) > 1
                            )
                            self.driver.switch_to.window(self.driver.window_handles[-1])
                            logging.debug("切换到新标签页")

                            # 等待节目详细信息页面加载完成
                            try:
                                WebDriverWait(self.driver, 15).until(
                                    EC.presence_of_element_located((By.CLASS_NAME, "resource-item-title"))
                                )
                                logging.info("成功进入节目详细信息页面")
                                self.remove_blur_and_disable_styles()
                                self.remove_vip_gate_overlay()
                            except TimeoutException:
                                logging.error("节目详细信息页面加载超时")
                                self.driver.close()  # 关闭新标签页
                                self.driver.switch_to.window(self.driver.window_handles[0])  # 切回原标签页
                                continue

                            # 获取所有分页的资源列表
                            categorized_results = {
                                "首选分辨率": {
                                    "单集": [],
                                    "集数范围": [],
                                    "全集": []
                                },
                                "备选分辨率": {
                                    "单集": [],
                                    "集数范围": [],
                                    "全集": []
                                },
                                "其他分辨率": {
                                    "单集": [],
                                    "集数范围": [],
                                    "全集": []
                                }
                            }

                            # 获取配置中的首选和备选分辨率
                            preferred_resolution = self.config.get('preferred_resolution', "未知分辨率")
                            fallback_resolution = self.config.get('fallback_resolution', "未知分辨率")
                            exclude_keywords_str = self.config.get("resources_exclude_keywords", "")
                            exclude_keywords = [kw.strip() for kw in exclude_keywords_str.split(',') if kw.strip()] if exclude_keywords_str else []

                            # 处理所有分页
                            page = 1
                            while True:
                                logging.info(f"正在处理第 {page} 页资源")
                                self.remove_blur_and_disable_styles()
                                
                                # 获取当前页的资源列表
                                try:
                                    resource_items = self._get_resource_items_with_retry()
                                    logging.info(f"第 {page} 页找到 {len(resource_items)} 个资源项")
                                except TimeoutException:
                                    logging.error(f"第 {page} 页资源加载超时")
                                    break
                                
                                filtered_resources = []  # 用于存储过滤后的资源项

                                for i in range(len(resource_items)):
                                    try:
                                        # 重新获取当前资源项以避免stale element异常
                                        current_resource = self._get_resource_item_with_retry(i)
                                        if not current_resource:
                                            continue
                                        
                                        # 提取资源标题
                                        resource_title_elem = current_resource.find_element(By.CLASS_NAME, "text-wrapper")
                                        resource_title = resource_title_elem.text
                                        resource_link = current_resource.find_element(By.CLASS_NAME, "detail-link").get_attribute("href")
                                        logging.debug(f"资源标题: {resource_title}, 链接: {resource_link}")

                                        # 检查是否包含排除关键词
                                        if any(keyword.strip() in resource_title for keyword in exclude_keywords):
                                            logging.debug(f"跳过包含排除关键词的资源: {resource_title}")
                                            continue

                                        # 添加到过滤后的资源列表
                                        filtered_resources.append(current_resource)

                                        # 提取详细信息
                                        details = self.extract_details_tvshow(resource_title, current_resource)
                                        resolution = details["resolution"]
                                        episode_type = details["episode_type"]
                                        logging.debug(f"解析出的分辨率: {resolution}, 类型: {episode_type}, 详细信息: {details}")

                                        # 如果集数类型为未知，跳过该结果
                                        if episode_type == "未知集数":
                                            logging.warning(f"跳过未知集数的资源: {resource_title}")
                                            continue

                                        # 根据分辨率和类型分类
                                        if resolution == preferred_resolution:
                                            categorized_results["首选分辨率"][episode_type].append({
                                                "title": resource_title,
                                                "link": resource_link,
                                                "resolution": resolution,
                                                "start_episode": details["start_episode"],
                                                "end_episode": details["end_episode"],
                                                "size": details.get("size", "未知大小")
                                            })
                                        elif resolution == fallback_resolution:
                                            categorized_results["备选分辨率"][episode_type].append({
                                                "title": resource_title,
                                                "link": resource_link,
                                                "resolution": resolution,
                                                "start_episode": details["start_episode"],
                                                "end_episode": details["end_episode"],
                                                "size": details.get("size", "未知大小")
                                            })
                                        else:
                                            categorized_results["其他分辨率"][episode_type].append({
                                                "title": resource_title,
                                                "link": resource_link,
                                                "resolution": resolution,
                                                "start_episode": details["start_episode"],
                                                "end_episode": details["end_episode"],
                                                "size": details.get("size", "未知大小")
                                            })
                                    except Exception as e:
                                        logging.warning(f"解析资源项时出错: {e}")
                                        continue

                                logging.info(f"第 {page} 页过滤后剩余 {len(filtered_resources)} 个资源项")
                                
                                # 检查是否有下一页
                                try:
                                    next_button = self.driver.find_element(By.CSS_SELECTOR, ".page-btn.next-btn")
                                    if next_button.is_enabled():
                                        # 点击下一页
                                        self.driver.execute_script("arguments[0].click();", next_button)
                                        logging.info("点击下一页按钮")
                                        # 等待新页面加载
                                        WebDriverWait(self.driver, 10).until(
                                            EC.presence_of_element_located((By.CLASS_NAME, "resource-item-card-modern"))
                                        )
                                        page += 1
                                    else:
                                        logging.info("已到达最后一页")
                                        break
                                except Exception as e:
                                    logging.info("没有找到下一页按钮或已到达最后一页")
                                    break

                            # 保存结果到 JSON 文件
                            logging.debug(f"分类结果: {categorized_results}")
                            self.save_results_to_json(
                                title=item['剧集'],
                                year=item['年份'],
                                categorized_results=categorized_results,
                                season=item['季']
                            )

                            # 关闭新标签页并切回原标签页
                            self.driver.close()
                            self.driver.switch_to.window(self.driver.window_handles[0])
                            break  # 找到匹配的卡片后退出循环
                    except Exception as e:
                        logging.warning(f"解析节目信息时出错: {e}")
                if not found_match:
                    logging.info(f"未找到匹配的电视节目卡片: {item['剧集']} ({item['年份']})")
            except TimeoutException:
                logging.error("搜索结果为空或加载超时")
            except Exception as e:
                logging.error(f"搜索过程中出错: {e}")

    def _is_tv_card(self, card):
        """
        判断视频卡片是否为TV类型
        通过检查卡片左上角的标签来判断
        """
        try:
            # 查找卡片左上角的标签来判断是否为TV类型
            corner_tag = card.find_element(By.CSS_SELECTOR, ".corner-tag-left")
            corner_text = corner_tag.text
            if "全集" in corner_text or "更新至" in corner_text or "更至" in corner_text:
                logging.debug(f"检测到TV类型标签: {corner_text}")
                return True
        except Exception as e:
            # 未找到左上角标签或标签不包含TV类型标识
            pass
        
        return False

    def _clean_tv_title(self, title):
        """
        清理电视节目标题，移除季相关字样
        """
        # 移除"第X季"格式的字样（包括中文数字和阿拉伯数字）
        title = re.sub(r'第[一二三四五六七八九十\d]+季', '', title)
        
        # 移除"季X"格式的字样
        title = re.sub(r'季[一二三四五六七八九十\d]+', '', title)
        
        # 移除"第X部"格式的字样（有时也会出现在标题中）
        title = re.sub(r'第[一二三四五六七八九十\d]+部', '', title)
        
        # 移除" Season X"或" S\d+"格式的字样（英文季标识）
        title = re.sub(r'\s*(Season\s*\d+|S\d+)', '', title, flags=re.IGNORECASE)
        
        # 移除可能产生的多余空格
        title = re.sub(r'\s+', ' ', title).strip()
        
        return title

    def _get_resource_items_with_retry(self, max_retries=3):
        """
        带重试机制获取资源项列表
        """
        for attempt in range(max_retries):
            try:
                WebDriverWait(self.driver, 10).until(
                    EC.presence_of_element_located((By.CLASS_NAME, "resource-item-card-modern"))
                )
                return self.driver.find_elements(By.CLASS_NAME, "resource-item-card-modern")
            except Exception as e:
                if attempt < max_retries - 1:
                    logging.warning(f"获取资源项列表失败，第 {attempt + 1} 次重试: {e}")
                    time.sleep(1)
                else:
                    raise e

    def _get_resource_item_with_retry(self, index, max_retries=3):
        """
        带重试机制获取单个资源项
        """
        for attempt in range(max_retries):
            try:
                resource_items = self.driver.find_elements(By.CLASS_NAME, "resource-item-card-modern")
                if index < len(resource_items):
                    return resource_items[index]
                else:
                    return None
            except Exception as e:
                if attempt < max_retries - 1:
                    logging.warning(f"获取第 {index} 个资源项失败，第 {attempt + 1} 次重试: {e}")
                    time.sleep(1)
                else:
                    logging.error(f"获取第 {index} 个资源项失败: {e}")
                    return None

    def save_results_to_json(self, title, year, categorized_results, season=None):
        """将结果保存到 JSON 文件"""
        # 根据是否有季信息来决定文件名格式
        if season:
            file_name = f"{title}-S{season}-{year}-BT0.json"
        else:
            file_name = f"{title}-{year}-BT0.json"
        
        file_path = os.path.join("/tmp/index", file_name)
    
        try:
            # 检查并创建目录
            os.makedirs(os.path.dirname(file_path), exist_ok=True)
    
            # 检查文件是否存在
            if os.path.exists(file_path):
                logging.info(f"索引已存在，将覆盖: {file_path}")
    
            # 保存文件
            with open(file_path, 'w', encoding='utf-8') as f:
                json.dump(categorized_results, f, ensure_ascii=False, indent=4)
            logging.info(f"结果已保存到 {file_path}")
        except Exception as e:
            logging.error(f"保存结果到 JSON 文件时出错: {e}")

    def extract_details_movie(self, title, resource_element=None):
        """从标题中提取详细信息，如分辨率、音轨、字幕"""
        details = {
            "resolution": "未知分辨率",
            "audio_tracks": [],
            "subtitles": []
        }

        # 使用正则表达式提取分辨率
        resolution_match = re.search(r'(\d{3,4}p)', title, re.IGNORECASE)
        if resolution_match:
            details["resolution"] = resolution_match.group(1).lower()
        elif "4K" in title.upper():  # 匹配4K规则
            details["resolution"] = "2160p"

        # 提取方括号内的内容
        bracket_content_matches = re.findall(r'\[([^\]]+)\]', title)
        for content in bracket_content_matches:
            # 检查是否包含 "+" 或 "/"，如果有则分隔为多个信息
            parts = [part.strip() for part in re.split(r'[+/]', content)]

            for part in parts:
                # 匹配音轨信息
                if re.search(r'(音轨|配音)', part):
                    details["audio_tracks"].append(part)

                # 匹配字幕信息
                if re.search(r'(字幕)', part):
                    details["subtitles"].append(part)

        # 增加对 "国语中字" 的匹配
        if "国语中字" in title:
            details["audio_tracks"].append("国语配音")
            details["subtitles"].append("中文字幕")
        
        # 解析文件大小
        if resource_element:
            try:
                size_element = resource_element.find_element(By.CLASS_NAME, "size-tag")
                size_text = size_element.text
                # 提取文件大小数值和单位
                size_match = re.search(r'([\d.]+)\s*([GMK]B)', size_text)
                if size_match:
                    details["size"] = f"{size_match.group(1)} {size_match.group(2)}"
                else:
                    details["size"] = "未知大小"
            except Exception as e:
                logging.warning(f"解析文件大小时出错: {e}")
                details["size"] = "未知大小"
        else:
            details["size"] = "未知大小"

        return details

    def extract_details_tvshow(self, title_text, resource_element=None):
        """
        从标题中提取电视节目的详细信息，包括分辨率、集数范围等。
        """
        title_text = str(title_text)

        # 提取分辨率
        resolution_match = re.search(r'(\d{3,4}p)', title_text, re.IGNORECASE)
        if resolution_match:
            resolution = resolution_match.group(1).lower()
        elif "4K" in title_text.upper():  # 匹配4K规则
            resolution = "2160p"
        else:
            resolution = "未知分辨率"

        # 初始化集数范围
        start_episode = None
        end_episode = None
        episode_type = "未知集数"

        # 处理单集或集数范围格式
        episode_pattern = r"(?:EP|第)(\d{1,3})(?:[-~](?:EP|第)?(\d{1,3}))?"
        episode_match = re.search(episode_pattern, title_text, re.IGNORECASE)

        if episode_match:
            start_episode = int(episode_match.group(1))
            end_episode = int(episode_match.group(2)) if episode_match.group(2) else start_episode
            episode_type = "单集" if start_episode == end_episode else "集数范围"
        elif "全" in title_text:
            # 如果标题中包含"全"字，则认为是全集资源
            full_episode_pattern = r"全(\d{1,3})"
            full_episode_match = re.search(full_episode_pattern, title_text)

            if full_episode_match:
                start_episode = 1
                end_episode = int(full_episode_match.group(1))
                episode_type = "全集"
            else:
                start_episode = 1
                end_episode = None  # 表示未知的全集结束集数
                episode_type = "全集"
        elif re.search(r"(更至|更新至)(\d{1,3})集", title_text):
            # 匹配"更至XX集"或"更新至XX集"
            update_match = re.search(r"(更至|更新至)(\d{1,3})集", title_text)
            if update_match:
                start_episode = 1
                end_episode = int(update_match.group(2))
                episode_type = "集数范围"
                
        # 添加日志记录
        logging.debug(
            f"提取结果 - 标题: {title_text}, 分辨率: {resolution}, 开始集数: {start_episode}, "
            f"结束集数: {end_episode}, 集数类型: {episode_type}"
        )
        
        # 解析文件大小
        details = {
            "resolution": resolution,
            "start_episode": start_episode,
            "end_episode": end_episode,
            "episode_type": episode_type
        }
        
        if resource_element:
            try:
                size_element = resource_element.find_element(By.CLASS_NAME, "size-tag")
                size_text = size_element.text
                # 提取文件大小数值和单位
                size_match = re.search(r'([\d.]+)\s*([GMK]B)', size_text)
                if size_match:
                    details["size"] = f"{size_match.group(1)} {size_match.group(2)}"
                else:
                    details["size"] = "未知大小"
            except Exception as e:
                logging.warning(f"解析文件大小时出错: {e}")
                details["size"] = "未知大小"
        else:
            details["size"] = "未知大小"

        return details

    def run(self):
        # 加载配置文件
        self.load_config()

         # 新增：检查程序启用状态
        program_enabled = self.config.get("bt0_enabled", False)
        # 支持字符串和布尔类型
        if isinstance(program_enabled, str):
            program_enabled = program_enabled.lower() == "true"
        if not program_enabled:
            logging.info("站点已被禁用，立即退出。")
            exit(0)

        # 获取订阅电影信息
        all_movie_info = self.extract_movie_info()

        # 获取订阅电视节目信息
        all_tv_info = self.extract_tv_info()

        # 检查数据库中是否有有效订阅
        if not all_movie_info and not all_tv_info:
            logging.info("数据库中没有有效订阅，无需执行后续操作")
            exit(0)  # 退出程序

        # 获取基础 URL
        bt0_base_url = self.config.get("bt0_base_url", "")

        # 优先尝试 HTTP/API 快速路径，成功则无需启动浏览器
        if self.try_http_index(bt0_base_url, all_movie_info, all_tv_info):
            logging.info("HTTP 快速路径完成索引，跳过 WebDriver 初始化")
            return

        # 初始化WebDriver
        self.setup_webdriver()

        search_url = f"{bt0_base_url}/search?sb="

        # 检查滑动验证码
        self.site_captcha(bt0_base_url)

        # 搜索电影和建立索引
        if all_movie_info:
            self.search_movie(search_url, all_movie_info)

        # 搜索电视节目和建立索引
        if all_tv_info:
            self.search_tvshow(search_url, all_tv_info)

        # 清理工作，关闭浏览器
        self.driver.quit()
        logging.info("WebDriver关闭完成")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="媒体索引器")
    parser.add_argument("--manual", action="store_true", help="手动搜索模式")
    parser.add_argument("--type", type=str, choices=["movie", "tv"], help="搜索类型：movie 或 tv")
    parser.add_argument("--title", type=str, help="媒体标题")
    parser.add_argument("--year", type=int, help="媒体年份")
    parser.add_argument("--season", type=int, help="电视节目的季（可选，仅适用于电视节目）")
    parser.add_argument("--episodes", type=str, help="缺失的集数（可选，仅适用于电视节目），格式如：1,2,3")
    # 添加实例ID参数
    parser.add_argument("--instance-id", type=str, help="实例唯一标识符")
    args = parser.parse_args()

    indexer = MediaIndexer(instance_id=args.instance_id)

    if args.manual:
        # 加载配置文件
        indexer.load_config()

        # 新增：检查程序启用状态
        program_enabled = indexer.config.get("bt0_enabled", False)
        # 支持字符串和布尔类型
        if isinstance(program_enabled, str):
            program_enabled = program_enabled.lower() == "true"
        if not program_enabled:
            logging.info("站点已被禁用，立即退出。")
            exit(0)

        # 获取基础 URL
        bt0_base_url = indexer.config.get("bt0_base_url", "")

        # 准备手动搜索项
        movie_info = []
        tv_info = []
        if args.type == "movie":
            if args.title:
                # 确保年份为字符串类型
                movie_info = [{"标题": args.title, "年份": str(args.year)}]
            else:
                logging.error("手动搜索电影模式需要提供 --title 参数")
        elif args.type == "tv":
            if args.title:
                # 确保缺失集数为列表类型
                tv_info = [{
                    "剧集": args.title,
                    "年份": str(args.year),
                    "季": str(args.season) if args.season else "",
                    "缺失集数": [ep.strip() for ep in args.episodes.split(",")] if args.episodes else []
                }]
            else:
                logging.error("手动搜索电视节目模式需要提供 --title 参数")
        else:
            logging.error("手动搜索模式需要指定 --type 参数为 movie 或 tv")

        # 优先尝试 HTTP/API 快速路径，成功则无需启动浏览器
        if (movie_info or tv_info) and indexer.try_http_index(bt0_base_url, movie_info, tv_info):
            logging.info("HTTP 快速路径完成索引，跳过 WebDriver 初始化")
        else:
            # 初始化 WebDriver
            indexer.setup_webdriver()

            search_url = f"{bt0_base_url}/search?sb="

            # 检查滑动验证码
            indexer.site_captcha(bt0_base_url)

            # 执行手动搜索
            if movie_info:
                indexer.search_movie(search_url, movie_info)
            elif tv_info:
                indexer.search_tvshow(search_url, tv_info)

            # 清理工作，关闭浏览器
            indexer.driver.quit()
            logging.info("WebDriver关闭完成")
    else:
        # 自动模式
        indexer.run()