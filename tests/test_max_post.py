import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import max_post


class LinkTests(unittest.TestCase):
    def test_detects_providers_by_host(self):
        cases = {
            'https://www.youtube.com/watch?v=abc': 'youtube',
            'https://youtu.be/abc': 'youtube',
            'https://m.youtube.com/live/abc': 'youtube',
            'https://rutube.ru/video/abc/': 'rutube',
            'https://vk.com/video-1_2': 'vk',
            'https://vkvideo.ru/video-1_2': 'vk',
            'https://example.com/live': '',
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(max_post.detect_provider(url), expected)

    def test_order_does_not_matter(self):
        text = 'RuTube https://rutube.ru/video/2/ VK https://vkvideo.ru/video-1_2 YouTube https://youtu.be/1'
        links, rest, unknown = max_post.split_message(text)
        self.assertEqual(
            links,
            {
                'rutube': 'https://rutube.ru/video/2/',
                'vk': 'https://vkvideo.ru/video-1_2',
                'youtube': 'https://youtu.be/1',
            },
        )
        self.assertEqual(rest, 'RuTube VK YouTube')
        self.assertEqual(unknown, [])

    def test_repeated_provider_replaces_link(self):
        links, _, _ = max_post.split_message(
            'https://youtu.be/old https://youtu.be/new'
        )
        self.assertEqual(links['youtube'], 'https://youtu.be/new')

    def test_punctuation_is_stripped(self):
        links, _, _ = max_post.split_message('(https://youtu.be/abc).')
        self.assertEqual(links['youtube'], 'https://youtu.be/abc')

    def test_unknown_link_is_reported(self):
        links, rest, unknown = max_post.split_message('смотри https://example.com/live')
        self.assertFalse(links)
        self.assertEqual(rest, 'смотри')
        self.assertEqual(unknown, ['https://example.com/live'])

    def test_multiline_text_keeps_newlines(self):
        text = 'Первая   строка\nhttps://youtu.be/abc\nВторая\t\tстрока'
        _, rest, _ = max_post.split_message(text)
        self.assertEqual(rest, 'Первая строка\n\nВторая строка')


class KeyboardTests(unittest.TestCase):
    def test_three_links_match_channel_layout(self):
        links = {
            'vk': 'https://vkvideo.ru/video-1_2',
            'youtube': 'https://youtu.be/1',
            'rutube': 'https://rutube.ru/video/2/',
        }
        buttons = max_post.keyboard(links)['payload']['buttons']
        self.assertEqual(
            [[b['text'] for b in row] for row in buttons],
            [['YouTube', 'RuTube'], ['VK Видео']],
        )
        for row in buttons:
            for button in row:
                self.assertEqual(button['type'], 'link')

    def test_one_link_one_row(self):
        buttons = max_post.keyboard({'vk': 'https://vkvideo.ru/video-1_2'})
        self.assertEqual(len(buttons['payload']['buttons']), 1)

    def test_shared_rows_for_telegram_and_max(self):
        links = {
            'vk': 'https://vkvideo.ru/video-1_2',
            'youtube': 'https://youtu.be/1',
            'rutube': 'https://rutube.ru/video/2/',
        }
        rows = max_post.link_rows(links)
        self.assertEqual(
            [[text for text, _ in row] for row in rows],
            [['YouTube', 'RuTube'], ['VK Видео']],
        )

    def test_body_has_image_and_keyboard(self):
        links = {'youtube': 'https://youtu.be/1'}
        body = max_post.message_body('Утреннее служение', links, 'token')
        self.assertEqual(body['text'], 'Утреннее служение')
        self.assertEqual(
            [a['type'] for a in body['attachments']], ['image', 'inline_keyboard']
        )

    def test_fallback_puts_links_in_text(self):
        links = {'youtube': 'https://youtu.be/1'}
        body = max_post.message_body('', links, 'token', with_keyboard=False,
                                     links_in_text=True)
        self.assertEqual(body['text'], 'YouTube: https://youtu.be/1')
        self.assertEqual([a['type'] for a in body['attachments']], ['image'])

    def test_upload_token_shapes(self):
        self.assertEqual(max_post._upload_token({'token': 'a'}), 'a')
        self.assertEqual(
            max_post._upload_token({'photos': {'0': {'token': 'b'}}}), 'b'
        )
        self.assertEqual(
            max_post._upload_token({'photos': {'photoIds': {'x': {'token': 'c'}}}}),
            'c',
        )
        self.assertEqual(max_post._upload_token({}), '')


if __name__ == '__main__':
    unittest.main()
