# -*- coding: utf-8 -*-
"""
济南市专业技术人员继续教育公共服务平台 - 自动学习脚本（多浏览器并行版）
使用方法: 双击 启动学习.bat 或 python auto_learn.py
  打开N个浏览器 -> 用户逐个登录 -> 自动扫描课程 -> 并行刷课
"""

import sys
import os
import json
import time
import logging
import threading
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException

# ============ 日志配置 ============
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] [S%(sid)s] %(message)s',
    datefmt='%H:%M:%S'
)

# 带session id的log适配器
class SidLogAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        kwargs['extra'] = {'sid': self.extra.get('sid', '?')}
        return msg, kwargs

def make_log(session_id):
    return SidLogAdapter(logging.getLogger('AutoLearn'), {'sid': session_id})

# ============ 文件路径 ============
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
QUESTION_BANK_FILE = os.path.join(SCRIPT_DIR, 'question_bank.json')

BASE_URL = 'http://111.34.208.70:9091'
LOGIN_URL = 'http://111.34.208.70:9090/'


# ============================================================
#  题库（线程安全）
# ============================================================
class QuestionBank:
    def __init__(self):
        self.filepath = QUESTION_BANK_FILE
        self.data = {}
        self.lock = threading.Lock()
        self._load()

    def _load(self):
        if os.path.exists(self.filepath):
            try:
                with open(self.filepath, 'r', encoding='utf-8') as f:
                    self.data = json.load(f)
            except Exception:
                pass

    def _save(self):
        try:
            tmp = self.filepath + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.filepath)
        except Exception:
            pass

    def record(self, title, options, chosen_option, is_correct):
        with self.lock:
            if title not in self.data:
                self.data[title] = {'options': options, 'tried': [], 'correct': None}
            entry = self.data[title]
            for opt in options:
                if opt not in entry['options']:
                    entry['options'].append(opt)
            if chosen_option not in entry['tried']:
                entry['tried'].append(chosen_option)
            if is_correct:
                entry['correct'] = chosen_option
            self._save()

    def pick_option(self, title, current_options):
        with self.lock:
            entry = self.data.get(title)
            if not entry:
                return 0, '新题'
            if entry.get('correct'):
                for i, opt in enumerate(current_options):
                    if opt == entry['correct']:
                        return i, f'题库命中: {entry["correct"]}'
            tried = entry.get('tried', [])
            for i, opt in enumerate(current_options):
                if opt not in tried:
                    return i, f'未尝试: {opt}'
            return 0, '重新选第一个'


# ============================================================
#  共享用户信息（线程安全，所有浏览器共用）
# ============================================================
class UserInfo:
    def __init__(self, filepath):
        self.filepath = filepath
        self.username = ''
        self.courses = []
        self.lock = threading.Lock()
        self._load()

    def _load(self):
        if os.path.exists(self.filepath):
            try:
                with open(self.filepath, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                self.username = data.get('username', '')
                self.courses = data.get('courses', [])
            except Exception:
                pass

    def _save(self):
        try:
            with open(self.filepath, 'w', encoding='utf-8') as f:
                json.dump({'username': self.username, 'courses': self.courses},
                          f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def save_username(self, name):
        with self.lock:
            if self.username and self.username != name:
                self.courses = []
            self.username = name
            self._save()

    def save_courses(self, courses):
        with self.lock:
            old = {c['name']: c for c in self.courses}
            merged = []
            for c in courses:
                entry = dict(c)
                old_entry = old.get(c['name'])
                if old_entry:
                    entry['completed'] = old_entry.get('completed', False)
                    entry['in_progress'] = old_entry.get('in_progress', False)
                    entry['claimed_by'] = old_entry.get('claimed_by', None)
                merged.append(entry)
            self.courses = merged
            self._save()

    def claim_next(self, session_id):
        """原子操作：领取下一门未完成、未被领取的课程，返回课程dict或None"""
        with self.lock:
            for c in self.courses:
                if not c.get('completed') and not c.get('in_progress'):
                    c['in_progress'] = True
                    c['claimed_by'] = session_id
                    self._save()
                    return dict(c)
            return None

    def mark_completed(self, name):
        with self.lock:
            for c in self.courses:
                if c['name'] == name:
                    c['completed'] = True
                    c['in_progress'] = False
                    c['claimed_by'] = None
                    self._save()
                    return

    def release_course(self, name):
        """释放课程（进入失败时调用，让其他session可以领取）"""
        with self.lock:
            for c in self.courses:
                if c['name'] == name:
                    c['in_progress'] = False
                    c['claimed_by'] = None
                    self._save()
                    return

    def count_completed(self):
        with self.lock:
            return sum(1 for c in self.courses if c.get('completed'))

    @property
    def total(self):
        return len(self.courses)


# ============================================================
#  浏览器 & 登录
# ============================================================
def create_driver():
    options = webdriver.ChromeOptions()
    options.add_experimental_option('detach', False)
    options.add_argument('--disable-blink-features=AutomationControlled')
    options.add_experimental_option('excludeSwitches', ['enable-automation'])
    options.add_argument('--window-size=1280,800')
    driver = webdriver.Chrome(options=options)
    driver.implicitly_wait(3)
    return driver


def wait_for_login(driver, log):
    driver.get(LOGIN_URL)
    start = time.time()
    while time.time() - start < 600:
        if '9091' in driver.current_url and ('/index' in driver.current_url or '/my/' in driver.current_url):
            return True
        time.sleep(2)
    return False


def get_username(driver):
    return driver.execute_script("""
        var el = document.querySelector('li.set-ff a') ||
                 document.querySelector('li.f16.info a');
        if (!el) return '';
        return el.textContent.trim().replace(/[\\s\\S]*?(\\S+)\\s*资料设置/, '$1').replace(/\\s+/g,' ').split(' ')[0];
    """)


def ensure_homepage(driver):
    if '/index' in driver.current_url and '9091' in driver.current_url:
        return
    driver.get(BASE_URL + '/index')
    time.sleep(3)


# ============================================================
#  课程扫描
# ============================================================
def get_available_years(driver):
    ensure_homepage(driver)
    time.sleep(2)
    years = driver.execute_script("""
        var tabs = document.querySelectorAll('li.uli2 a, li[class*="uli"] a');
        var years = [];
        tabs.forEach(function(a) {
            var t = a.textContent.trim();
            if (/^20\\d\\d$/.test(t)) years.push(t);
        });
        return years;
    """)
    return years or ['2026']


def get_current_page_courses(driver):
    return driver.execute_script("""
        var rows = document.querySelectorAll('table tbody tr');
        var courses = [];
        rows.forEach(function(row) {
            var nameLink = row.querySelector('td:first-child a');
            var cells = row.querySelectorAll('td');
            courses.push({
                name: nameLink ? nameLink.textContent.trim() : '',
                href: nameLink ? nameLink.getAttribute('href') : '',
                hours: cells[2] ? cells[2].textContent.trim() : '',
                year: cells[3] ? cells[3].textContent.trim() : ''
            });
        });
        return courses;
    """)


def get_pagination_info(driver):
    return driver.execute_script("""
        var el = document.querySelector('.pagination-page-info');
        if (!el) return {total: 1};
        var m = el.textContent.trim().match(/第(\\d+)\\/(\\d+)页/);
        return m ? {total: parseInt(m[2])} : {total: 1};
    """)


def scan_all_courses(driver, year, log):
    ensure_homepage(driver)
    time.sleep(2)
    driver.execute_script(f"""
        var tabs = document.querySelectorAll('li a');
        for (var i = 0; i < tabs.length; i++) {{
            if (tabs[i].textContent.trim() === '{year}') {{ tabs[i].click(); break; }}
        }}
    """)
    time.sleep(2)

    all_courses, seen = [], set()
    for c in get_current_page_courses(driver):
        if c['name'] and c['name'] not in seen:
            all_courses.append(c); seen.add(c['name'])

    total_pages = get_pagination_info(driver).get('total', 1)
    for page in range(2, total_pages + 1):
        clicked = driver.execute_script("""
            var pag = document.querySelector('.pagination[ul-tag="page"]');
            if (!pag) return false;
            var next = pag.querySelector('li[li-tag="next"]');
            if (next && !next.classList.contains('disabled')) { next.querySelector('a').click(); return true; }
            return false;
        """)
        if not clicked:
            break
        time.sleep(2)
        for c in get_current_page_courses(driver):
            if c['name'] and c['name'] not in seen:
                all_courses.append(c); seen.add(c['name'])

    log.info(f'扫描到 {len(all_courses)} 门课程')
    return all_courses


# ============================================================
#  进入课程
# ============================================================
def enter_course(driver, course, log):
    ensure_homepage(driver)
    time.sleep(2)
    href = course.get('href', '')
    if href:
        driver.get(BASE_URL + href if href.startswith('/') else href)
    time.sleep(3)

    if 'train/my-class-detail' not in driver.current_url and 'train/detail' not in driver.current_url:
        return False

    clicked = driver.execute_script("""
        var btn = document.getElementById('continueLearning-key');
        if (btn) { btn.click(); return true; }
        var spans = document.querySelectorAll('span.centertext1-span1');
        for (var i = 0; i < spans.length; i++) {
            if (spans[i].textContent.trim() === '开始学习') { spans[i].click(); return true; }
        }
        return false;
    """)
    if not clicked:
        driver.execute_script(
            "var btn=document.querySelector('.modal-footer .btn-primary');if(btn&&btn.textContent.trim()==='开始学习')btn.click();"
        )
        time.sleep(1)
        clicked = driver.execute_script(
            "var btn=document.getElementById('continueLearning-key');if(btn){btn.click();return true;}return false;"
        )
    if clicked:
        time.sleep(3)
        return True
    return False


# ============================================================
#  页面操作
# ============================================================
def get_player_info(driver):
    return driver.execute_script("""
        var p = window.baiJiaYunPlayer;
        if (!p) return null;
        return {currentTime:p.currentTime, duration:p.duration, paused:p.paused, ended:p.ended, popuping:p.popuping};
    """)


def get_active_progress(driver):
    el = driver.execute_script(
        "var e=document.querySelector('li.videoLi.active .badge');return e?e.textContent.trim():'0%';"
    )
    return el


def is_question_visible(driver):
    return driver.execute_script(
        "var w=document.querySelector('.bplayer-question-wrap');return w?window.getComputedStyle(w).display!=='none':false;"
    )


def get_question_info(driver):
    return driver.execute_script("""
        var w=document.querySelector('.bplayer-question-wrap');
        if(!w)return null;
        var title=w.querySelector('.title');
        var items=w.querySelectorAll('.option-item');
        var opts=[],vi=[];
        items.forEach(function(it,i){
            if(window.getComputedStyle(it).display!=='none'){
                var ch=it.querySelector('.option-char'),co=it.querySelector('.option-item-content');
                opts.push((ch?ch.textContent.trim():'')+': '+(co?co.textContent.trim():''));
                vi.push(i);
            }
        });
        return{title:title?title.textContent.trim():'',options:opts};
    """)


def handle_question(driver, bank, log):
    time.sleep(1.5)
    info = get_question_info(driver)
    if not info:
        driver.execute_script("var b=document.querySelector('.bplayer-question-footer .skip');if(b)b.click();")
        time.sleep(1)
        driver.execute_script("var b=document.querySelector('.result .complete');if(b)b.click();")
        return

    title = info.get('title', '')
    options = info.get('options', [])
    key = title if title else '|'.join(options)
    idx, reason = bank.pick_option(key, options)
    chosen = options[idx] if idx < len(options) else ''
    log.info(f'答题: {chosen} ({reason})')

    driver.execute_script(f"""
        var items=document.querySelectorAll('.bplayer-question-wrap .option-item');
        var vis=[];items.forEach(function(it){{if(window.getComputedStyle(it).display!=='none')vis.push(it);}});
        if(vis[{idx}])vis[{idx}].click();
    """)
    time.sleep(0.5)
    driver.execute_script("var b=document.querySelector('.bplayer-question-footer .commit');if(b)b.click();")
    time.sleep(2.5)

    result = driver.execute_script("""
        var r=document.querySelector('.bplayer-question-wrap .result');
        if(!r||window.getComputedStyle(r).display==='none')return null;
        var c=r.querySelector('.answer-image.correct');
        if(c&&window.getComputedStyle(c).display!=='none')return{correct:true};
        return{correct:false};
    """)
    ok = result.get('correct', False) if result else False
    log.info('✓ 正确' if ok else '✗ 错误')
    time.sleep(1)
    driver.execute_script("var b=document.querySelector('.result .complete');if(b)b.click();")
    bank.record(key, options, chosen, ok)
    time.sleep(0.5)


# ============================================================
#  单个session完整流程（在一个浏览器中运行）
# ============================================================
def run_session(session_id, driver, bank, user_info, year):
    """一个独立浏览器session的学习流程（浏览器已登录）"""
    log = make_log(session_id)
    log.info('开始学习...')

    username = get_username(driver)
    if username:
        log.info(f'用户: {username}')
        user_info.save_username(username)

    # 只有一个session负责扫描（第一个到达的）
    if user_info.total == 0:
        courses = scan_all_courses(driver, year, log)
        user_info.save_courses(courses)

    if user_info.total == 0:
        log.info('无课程')
        driver.quit()
        return

    total = user_info.total
    log.info(f'共 {total} 门课程，开始领取...')

    # 循环领取并学习
    while True:
        course = user_info.claim_next(session_id)
        if not course:
            log.info('没有更多待学习课程')
            break

        done = user_info.count_completed()
        short = course['name'][:15]
        log.info(f'领取课程 [{done+1}/{total}]: {short}...')

        if not enter_course(driver, course, log):
            log.warning('进入失败，释放课程')
            user_info.release_course(course['name'])
            time.sleep(3)
            continue

        time.sleep(3)
        if 'learning/index' not in driver.current_url:
            log.warning('未进入学习页，释放课程')
            user_info.release_course(course['name'])
            continue

        # 学习循环
        q_count = 0
        last_prog = ''
        while True:
            try:
                if 'learning/index' not in driver.current_url:
                    break

                # 答题
                if is_question_visible(driver):
                    q_count += 1
                    handle_question(driver, bank, log)
                    continue

                player = get_player_info(driver)
                if not player:
                    completed = driver.execute_script(
                        "return document.body.innerText.includes('您已完成');"
                    )
                    if completed:
                        log.info('课程已完成!')
                        break
                    time.sleep(5)
                    continue

                # 恢复播放
                if player.get('popuping') is False and player.get('paused'):
                    driver.execute_script("var p=window.baiJiaYunPlayer;if(p&&p.paused)p.play();")

                # 进度
                prog = get_active_progress(driver)
                if prog != last_prog:
                    ct = player.get('currentTime', 0)
                    dur = player.get('duration', 0)
                    if dur > 0:
                        log.info(f'{prog} | {int(ct)//60}:{int(ct)%60:02d}/{int(dur)//60}:{int(dur)%60:02d}')
                    last_prog = prog

                # 100% -> 下一个视频
                if prog.strip() == '100%':
                    time.sleep(1)
                    r = driver.execute_script("""
                        var items=document.querySelectorAll('li.videoLi');
                        var found=false;
                        for(var i=0;i<items.length;i++){
                            if(found){var info=items[i].querySelector('.video-info');if(info){info.click();return{ok:true,t:info.textContent.trim().substring(0,40)};}}
                            if(items[i].classList.contains('active'))found=true;
                        }
                        for(var i=0;i<items.length;i++){
                            var b=items[i].querySelector('.badge');
                            if((!b||b.textContent.trim()!=='100%')&&!items[i].classList.contains('active')){
                                var info=items[i].querySelector('.video-info');if(info){info.click();return{ok:true,t:info.textContent.trim().substring(0,40)};}
                            }
                        }
                        return{ok:false};
                    """)
                    if r.get('ok'):
                        log.info(f'切换: {r.get("t","")}')
                        q_count = 0
                        last_prog = ''
                    else:
                        time.sleep(2)
                        progs = driver.execute_script("""
                            var items=document.querySelectorAll('li.videoLi .badge');
                            var a=[];items.forEach(function(b){a.push(b.textContent.trim());});return a;
                        """)
                        if progs and all(p == '100%' for p in progs):
                            log.info('所有视频完成!')
                            break

                if player.get('paused') and not player.get('ended'):
                    driver.execute_script("var p=window.baiJiaYunPlayer;if(p&&p.paused)p.play();")

                time.sleep(5)
            except Exception as e:
                log.error(f'出错: {e}')
                time.sleep(5)

        user_info.mark_completed(course['name'])
        log.info(f'进度: {user_info.count_completed()}/{total}')

    log.info('全部课程学习完成!')
    driver.quit()


# ============================================================
#  主流程
# ============================================================
def main():
    # 选择并行数
    print('\n========================================')
    print('  济南继续教育 - 自动学习工具')
    print('========================================')
    session_count = 1

    # 先开一个浏览器选年份
    print('正在打开浏览器...')
    first_driver = create_driver()
    first_driver.get(LOGIN_URL)
    print(f'\n请先在【浏览器1】中登录，登录后我来读取可选年份')
    print('=' * 40)

    # 等第一个登录
    start = time.time()
    while time.time() - start < 600:
        if '9091' in first_driver.current_url:
            break
        time.sleep(2)

    if '9091' not in first_driver.current_url:
        print('登录超时')
        first_driver.quit()
        return

    # 选年份
    years = get_available_years(first_driver)
    if len(years) == 1:
        year = years[0]
        print(f'检测到年份: {year}')
    else:
        print('\n可选年份:')
        for i, y in enumerate(years, 1):
            print(f'  {i}. {y}')
        while True:
            c = input('选择年份编号: ').strip()
            if c.isdigit() and 1 <= int(c) <= len(years):
                year = years[int(c) - 1]
                break

    print(f'\n已选择: {year}年')

    # 共享题库
    bank = QuestionBank()

    # 创建所有浏览器session
    drivers = [first_driver]
    if session_count > 1:
        for i in range(1, session_count):
            d = create_driver()
            d.get(LOGIN_URL)
            drivers.append(d)

        print(f'\n已打开 {session_count} 个浏览器窗口')
        print('请在每个浏览器中分别登录')
        print('所有浏览器登录完成后自动开始学习...')
        print('=' * 40)

        # 等所有浏览器登录完成
        for i, d in enumerate(drivers):
            if i == 0:
                continue  # 第一个已经登录了
            sys.stdout.write(f'\r等待浏览器{i+1}登录中...')
            sys.stdout.flush()
            start = time.time()
            while time.time() - start < 600:
                if '9091' in d.current_url:
                    break
                time.sleep(2)

    print(f'\n全部登录完成！开始并行学习 {year}年课程...\n')

    # 共享用户信息（所有session共用，线程安全）
    shared_user_info = UserInfo(os.path.join(SCRIPT_DIR, 'user_info.json'))

    # 启动多线程
    threads = []
    for i, driver in enumerate(drivers):
        sid = i + 1
        t = threading.Thread(target=run_session, args=(sid, driver, bank, shared_user_info, year), daemon=True)
        t.start()
        threads.append(t)

    # 等待所有线程结束
    for t in threads:
        t.join()

    print('\n全部完成!')


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\n用户中断')
