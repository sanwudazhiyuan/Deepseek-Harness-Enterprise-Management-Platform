import { expect, test } from '@playwright/test'

// Credentials come from the fixture database the smoke script provisions.
const username = process.env.DSHP_E2E_USERNAME ?? 'e2e-admin'
const password = process.env.DSHP_E2E_PASSWORD ?? 'E2ePassword123!'

test('an anonymous visitor is sent to the login page', async ({ page }) => {
  await page.goto('/admin/users')
  await expect(page).toHaveURL(/\/login$/)
  await expect(page.getByRole('heading', { name: 'DSH Platform' })).toBeVisible()
})

test('an admin signs in and creates a project from the console', async ({ page }) => {
  await page.goto('/login')
  await page.getByLabel('用户名').fill(username)
  await page.getByLabel('密码').fill(password)
  await page.getByRole('button', { name: /登\s*录/ }).click()

  // The bootstrap admin has no project grants, so the portal is empty here.
  await expect(page.getByRole('heading', { name: '我的项目' })).toBeVisible()
  await expect(page.getByText('暂无可访问的项目')).toBeVisible()

  await page.getByRole('link', { name: '管理台' }).click()
  await expect(page.getByText('DSH 管理台')).toBeVisible()

  await page.getByRole('link', { name: '项目', exact: true }).click()
  await page.getByRole('button', { name: '创建项目' }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByLabel('Key').fill('e2e-project')
  await dialog.getByLabel('名称').fill('E2E Project')
  await dialog.getByRole('button', { name: /确\s*定/ }).click()

  await expect(page.getByRole('cell', { name: 'e2e-project' })).toBeVisible()

  // 总览 is the usage dashboard; the standalone 用量 entry was removed.
  await page.getByRole('link', { name: '总览' }).click()
  await expect(page.getByRole('heading', { name: '总览' })).toBeVisible()
})